<?php
declare(strict_types=1);

namespace Azom\Mekede;

use RuntimeException;

defined('ABSPATH') || exit;

final class Settings
{
    private const CODEX_IMAGE_LIMITS = ['codex_image_day' => 250, 'codex_image_limit' => 50000];

    /** A cached miss is as stale as a cached value during a long running cron/CLI request. */
    public static function refresh(): void
    {
        foreach (['azmk_paused', 'azmk_settings', 'azmk_sealed', 'azmk_ai_stop', 'notoptions'] as $name) {
            wp_cache_delete($name, 'options');
        }
    }

    /** No paid work, site crawling or publishing on activation. */
    public static function get(): array
    {
        $models = AI::models();
        $defaults = [
            'daily' => false, 'auto' => false, 'ai' => false, 'generate' => true,
            'auto_brands' => [], 'auto_mapped' => false, 'auto_fit' => false, 'auto_after' => 0,
            'text_auth' => 'api', 'chat_profile' => '', 'chat_model' => '', 'chat_limit' => 0,
            'codex_profile' => '', 'codex_model' => '',
            'image_auth' => 'api', 'codex_image_day' => 0, 'codex_image_limit' => 0,
            'text_model' => array_key_first($models['copy']), 'image_model' => array_key_first($models['image']),
            'limit' => 0, 'per_day' => 0, 'gallery' => 4, 'player_cat' => 0, 'accessory_cat' => 0,
            'rules' => [], 'draft_only' => true, 'revision' => '',
        ];
        $values = get_option('azmk_settings', []);
        return (is_array($values) ? array_intersect_key($values, $defaults) : []) + $defaults;
    }

    public static function paused(): bool
    {
        return (defined('AZOM_MEKEDE_KILL') && AZOM_MEKEDE_KILL)
            || (bool) get_option('azmk_paused', false);
    }

    /** A settings form opened before a disconnect or a budget edit may not silently re-enable work. */
    public static function snapshot(array $values): string
    {
        return hash_hmac('sha256', Store::json([$values, get_option('azmk_sealed', []),
            defined('AZOM_MEKEDE_TEXT_KEY') ? AZOM_MEKEDE_TEXT_KEY : null,
            defined('AZOM_MEKEDE_IMAGE_KEY') ? AZOM_MEKEDE_IMAGE_KEY : null]), wp_salt('nonce'));
    }

    public static function publishing(): bool
    {
        return !self::get()['draft_only'] && !(defined('AZOM_MEKEDE_DRAFT_ONLY') && AZOM_MEKEDE_DRAFT_ONLY)
            && !self::paused();
    }

    public static function money(string $value): int
    {
        if (!preg_match('/\A(0|[1-9]\d{0,3})(?:[.,](\d{1,2}))?\z/', trim($value), $m)) {
            throw new RuntimeException('Ange månadsgränsen i USD med högst två decimaler, mellan 0 och 9 999,99.');
        }
        return (int) $m[1] * 1000000 + (int) str_pad($m[2] ?? '', 2, '0') * 10000;
    }

    public static function series(string $input): string
    {
        $input = trim($input);
        if ($input !== '' && !preg_match('~\A[\pL\pN][\pL\pN +./-]{0,39}\z~u', $input)) {
            throw new RuntimeException('Ange en kort modellbeteckning med högst 40 tecken, utan prefixet AZOM.');
        }
        return trim((string) preg_replace('/^AZOM(?:\s+|$)/i', '', $input));
    }

    /** Only explicit, whole-word mappings. Conflicting matches are a review task. */
    public static function match(array $source, array $rules): string
    {
        $values = self::matches($source, $rules);
        return count($values) === 1 ? (string) reset($values) : '';
    }

    public static function matches(array $source, array $rules): array
    {
        $values = [];
        foreach ($rules as $pattern => $series) {
            $word = '/(?<![\pL\pN])' . preg_quote((string) $pattern, '/') . '(?![\pL\pN])/iu';
            if (preg_match($word, $source['title']) || preg_match($word, $source['category'] ?? '')) {
                $values[$series] = true;
            }
        }
        return array_keys($values);
    }

    /** The worker repeats this test on the locked row before any automatic model work. */
    public static function autofillAllowed(array $item, array $settings): bool
    {
        if (isset($item['source']) && empty($item['work']['series_override'])
            && self::match($item['source'], $settings['rules']) !== ($item['series'] ?? '')) {
            // A queued job may outlive its mapping. The old series must not reach a new model call.
            return false;
        }
        return ($item['kind'] ?? '') === 'player' && empty($item['wc_id'])
            && (empty($settings['auto_brands']) || in_array($item['brand'] ?? '', $settings['auto_brands'], true))
            && (empty($settings['auto_mapped']) || trim((string) ($item['series'] ?? '')) !== '')
            && (empty($settings['auto_fit']) || (!empty($item['brand']) && !empty($item['model'])
                && Store::yearSpan((string) ($item['years'] ?? '')) !== null))
            && (empty($settings['auto_after']) || (int) ($item['first_seen'] ?? 0) > (int) $settings['auto_after']);
    }

    /** The preview and save paths must agree. A damaged selection must not broaden the scope. */
    public static function scope(array $input, array $values): array
    {
        if (!isset($input['scope_present'])) {
            return $values;
        }
        $brands = $input['auto_brands'] ?? [];
        if (!is_array($brands) || count($brands) > 200 || count(array_filter($brands, 'is_string')) !== count($brands)) {
            throw new RuntimeException('Kontrollera urvalet av bilmärken.');
        }
        $available = array_unique(array_merge(Store::brands(), $values['auto_brands']));
        if (array_diff($brands, $available)) {
            throw new RuntimeException('Ett valt märke finns inte i listan. Ladda om sidan och kontrollera urvalet.');
        }
        if (($input['auto_scope'] ?? '') === 'selected') {
            if (!$brands) {
                throw new RuntimeException('Välj minst ett märke för automatiken eller välj alla märken.');
            }
            $values['auto_brands'] = array_values(array_unique($brands));
        } elseif (($input['auto_scope'] ?? '') === 'all') {
            $values['auto_brands'] = [];
        } else {
            throw new RuntimeException('Ange vilka bilmärken som får förberedas automatiskt.');
        }
        foreach (['auto_fit', 'auto_mapped'] as $key) {
            $values[$key] = ($input[$key] ?? '') === '1';
        }
        $values['auto_after'] = ($input['auto_future'] ?? '') === '1' ? ($values['auto_after'] ?: time()) : 0;
        return $values;
    }

    public static function parseRules(string $input): array
    {
        $rules = [];
        foreach (preg_split('/\R/u', $input) ?: [] as $line) {
            if (trim($line) === '') {
                continue;
            }
            $parts = array_map('trim', explode('=', $line));
            if (count($parts) !== 2 || !preg_match('~\A[\pL\pN][\pL\pN +./-]{0,63}\z~u', $parts[0])
                || ($series = self::series($parts[1])) === '' || count($rules) >= 150) {
                throw new RuntimeException('Ange en koppling per rad som källmodell = AZOM-serie, högst 150 rader.');
            }
            $key = mb_strtoupper($parts[0]);
            if (isset($rules[$key])) {
                throw new RuntimeException('Samma källmodell förekommer flera gånger i modellkopplingarna.');
            }
            $rules[$key] = $series;
        }
        return $rules;
    }

    private static function cipherKey(): string
    {
        if (!function_exists('sodium_crypto_secretbox')) {
            throw new RuntimeException('Aktivera Sodium eller ange API-nyckeln i serverkonfigurationen.');
        }
        return hash_hmac('sha256', 'azom-mekede/v1/' . get_current_blog_id() . '/' . home_url('/'), wp_salt('auth'), true);
    }

    private static function seal(#[\SensitiveParameter] string $key): string
    {
        if (!preg_match('/\Ask-[a-zA-Z0-9._-]{12,500}\z/', $key)) {
            throw new RuntimeException('Nyckeln ska vara en separat OpenAI-nyckel som börjar med sk-.');
        }
        $secret = self::cipherKey();
        $nonce = random_bytes(SODIUM_CRYPTO_SECRETBOX_NONCEBYTES);
        return base64_encode($nonce . sodium_crypto_secretbox($key, $nonce, $secret));
    }

    private static function key(string $purpose): string
    {
        $name = $purpose === 'text' ? 'AZOM_MEKEDE_TEXT_KEY' : 'AZOM_MEKEDE_IMAGE_KEY';
        if (defined($name)) {
            return trim((string) constant($name));
        }
        $keys = get_option('azmk_sealed', []);
        if (empty($keys[$purpose])) {
            return '';
        }
        $key = self::cipherKey();
        $bytes = base64_decode($keys[$purpose], true);
        $size = SODIUM_CRYPTO_SECRETBOX_NONCEBYTES;
        $value = $bytes && strlen($bytes) > $size
            ? sodium_crypto_secretbox_open(substr($bytes, $size), substr($bytes, 0, $size), $key) : false;
        if ($value === false) {
            throw new RuntimeException('API-nyckeln behöver sparas om efter byte av salts eller webbplatsadress.');
        }
        return $value;
    }

    public static function configured(string $purpose): bool
    {
        try {
            return self::key($purpose) !== '';
        } catch (\Throwable) {
            return false;
        }
    }

    public static function credentials(bool $requireCodexOwner = false): array
    {
        $config = self::get();
        $auth = $config['text_auth'];
        $plan = in_array($auth, AI::PLAN_ROUTES, true);
        $codexImage = AI::usesCodexImage($config);
        $apiImage = $config['generate'] && $config['image_auth'] === 'api';
        if ((!$plan && $auth !== 'api') || !is_bool($config['generate'])
            || !in_array($config['image_auth'], ['api', 'codex'], true)
            || !$config['ai'] || (!$config['limit'] && (!$plan || $apiImage))
            || !$config['per_day'] || self::paused()) {
            throw new BudgetStop('AI är avstängd, pausad eller saknar kostnadsgräns.');
        }
        if ($plan && !$config['chat_limit']) {
            throw new BudgetStop('Ange en månadsgräns för textjobb med ChatGPT och Codex.');
        }
        if ($codexImage) {
            foreach (self::CODEX_IMAGE_LIMITS as $field => $max) {
                if (!is_int($config[$field]) || $config[$field] < 1 || $config[$field] > $max) {
                    throw new BudgetStop('Ange både en dagsgräns och en månadsgräns för bildjobb med Codex.');
                }
            }
        }
        if (($auth === 'codex' || $codexImage)
            && !Codex::ready($config['codex_profile'], $config['codex_model'], $requireCodexOwner, $codexImage)) {
            throw new ConnectionStop($requireCodexOwner
                ? 'Kontrollera Codex-anslutningen. Bara den som anslöt kontot kan starta manuella jobb.'
                : 'Kontrollera Codex-anslutningen och modellvalet.');
        }
        if ($auth === 'chatgpt' && !Connection::ready($config['chat_profile'], $config['chat_model'])) {
            throw new ConnectionStop('Kontrollera ChatGPT-kontot och modellvalet.');
        }
        if ($auth === 'api' && !($config['text_key'] = self::key('text'))) {
            throw new BudgetStop('Spara en OpenAI-nyckel för produkttexter innan du startar.');
        }
        if ($apiImage) {
            $config['image_key'] = self::key('image') ?: ($config['text_key'] ?? '');
            if (!$config['image_key']) {
                throw new BudgetStop('Bildgenerering via API behöver en separat bildnyckel. Du kan stänga av bildgenerering.');
            }
        }
        return $config;
    }

    /** Existing image receipts remain tied to this Codex login and model independently of text billing. */
    public static function imageAccount(array $config): string
    {
        return hash('sha256', Store::json(['codex', $config['codex_profile'], $config['codex_model'], AI::CODEX_IMAGE_MODEL]));
    }

    public static function collectImage(string $pin): array
    {
        $config = self::get();
        if (!$config['ai'] || self::paused() || !AI::usesCodexImage($config)
            || !hash_equals(self::imageAccount($config), $pin)) {
            throw new BudgetStop('Bildtjänst eller konto har ändrats. Ingen ny bild har beställts.');
        }
        if (!Codex::ready($config['codex_profile'], $config['codex_model'], false, true)) {
            throw new ConnectionStop('Kontrollera Codex-anslutningen för att hämta den beställda bilden.');
        }
        return array_intersect_key($config, array_flip(['ai', 'generate', 'image_auth', 'codex_profile', 'codex_model']));
    }

    /** A queued plan request must never silently become an API-key charge after a settings change. */
    public static function routeId(#[\SensitiveParameter] array $config): string
    {
        $selection = match ($config['text_auth']) {
            'codex' => [$config['codex_profile'], $config['codex_model']],
            'chatgpt' => [$config['chat_profile'], $config['chat_model']],
            default => $config['text_model'],
        };
        // Never allow a queued job to spend against a replacement key, even with the same model.
        $image = AI::usesCodexImage($config)
            ? ['codex', $config['codex_profile'], $config['codex_model'], AI::CODEX_IMAGE_MODEL]
            : ($config['generate'] ? $config['image_model'] : '');
        $route = Store::json([$config['text_auth'], $selection, $image]);
        $textKey = $config['text_auth'] === 'api' ? ($config['text_key'] ?? self::key('text')) : '';
        $imageKey = $config['generate'] && $config['image_auth'] === 'api'
            ? ($config['image_key'] ?? (self::key('image') ?: $textKey)) : '';
        return $textKey === '' && $imageKey === '' ? hash('sha256', $route)
            : hash_hmac('sha256', $route, $textKey . "\0" . $imageKey);
    }

    public static function save(#[\SensitiveParameter] array $input): void
    {
        $values = self::get();
        $previousRules = $values['rules'];
        $keys = get_option('azmk_sealed', []);
        foreach (['text', 'image'] as $name) {
            if (!empty($input['forget_' . $name])) {
                unset($keys[$name]);
            } elseif (trim($input[$name . '_key'] ?? '') !== '') {
                $keys[$name] = self::seal(trim($input[$name . '_key']));
            }
            $selected = $input[$name . '_model'] ?? '';
            if (!isset(AI::models()[$name === 'text' ? 'copy' : 'image'][$selected])) {
                throw new RuntimeException('Välj en modell i listan.');
            }
            $values[$name . '_model'] = $selected;
        }
        foreach (['daily', 'auto', 'ai', 'generate'] as $key) {
            $values[$key] = ($input[$key] ?? '') === '1';
        }
        // Unlocking publication requires a separate, deliberate action, never a missed checkbox.
        if (($input['lock_publication'] ?? '') === '1') {
            $values['draft_only'] = true;
        }
        $values['limit'] = self::money((string) ($input['limit'] ?? '0'));
        $auth = $input['text_auth'] ?? $values['text_auth'];
        $chatLimit = filter_var($input['chat_limit'] ?? $values['chat_limit'], FILTER_VALIDATE_INT,
            ['options' => ['min_range' => 0, 'max_range' => 50000]]);
        $plan = in_array($auth, AI::PLAN_ROUTES, true);
        if ((!$plan && $auth !== 'api') || $chatLimit === false) {
            throw new RuntimeException('Kontrollera anslutningen och ange mellan 0 och 50 000 jobb med ChatGPT och Codex per månad.');
        }
        $values['chat_limit'] = $chatLimit;
        $values['text_auth'] = $auth;
        $values['image_auth'] = $input['image_auth'] ?? $values['image_auth'];
        if (!in_array($values['image_auth'], ['api', 'codex'], true)) {
            throw new RuntimeException('Välj en giltig bildtjänst.');
        }
        foreach (self::CODEX_IMAGE_LIMITS as $key => $max) {
            $raw = $input[$key] ?? $values[$key];
            $number = filter_var($raw, FILTER_VALIDATE_INT,
                ['options' => ['min_range' => 0, 'max_range' => $max]]);
            if ($number === false || (!is_string($raw) && !is_int($raw))) {
                throw new RuntimeException('Ange heltal för bildjobb med Codex, högst 250 per dag och 50 000 per månad.');
            }
            $values[$key] = $number;
        }
        $codexImage = AI::usesCodexImage($values);
        if ($auth === 'codex' || $codexImage) {
            // An old browser tab may refer to a different login, even when the model name still matches.
            $profile = $input['codex_profile'] ?? '';
            $model = $input['codex_model'] ?? '';
            $panel = Codex::panel();
            if ($values['ai'] && $codexImage && !empty($panel['imageBlocked'])) {
                throw new RuntimeException('Det här kontot saknar stöd för bildgenerering i Codex. Stäng av nya huvudbilder eller byt konto.');
            }
            $valid = $panel['state'] === 'connected' && is_string($profile)
                && preg_match('/\A[a-f0-9]{32}\z/', $profile) && hash_equals($panel['profile'], $profile)
                && is_string($model) && isset($panel['models'][$model]) && Codex::ready($profile, $model, true);
            if (!$valid && $values['ai']) {
                throw new RuntimeException('Kontrollera att ditt Codex-konto är anslutet. Ladda om sidan och välj en tillgänglig modell.');
            }
            // The off switch also works with a stale form, a disconnected account or an offline service.
            $values['codex_profile'] = $valid ? $profile : '';
            $values['codex_model'] = $valid ? $model : '';
        }
        if ($auth === 'chatgpt') {
            $account = $input['chat_profile'] ?? '';
            $model = is_string($account) ? ($input['chat_models'][$account] ?? '') : '';
            $valid = is_string($account) && $account !== '' && is_string($model) && $model !== ''
                && Connection::ready($account, $model, true);
            if (!$valid && $values['ai']) {
                throw new RuntimeException('Anslut ditt ChatGPT-konto och välj en modell som finns på det kontot.');
            }
            $values['chat_profile'] = $valid ? $account : '';
            $values['chat_model'] = $valid ? $model : '';
        }
        $values['rules'] = self::parseRules($input['rules'] ?? '');
        $values = self::scope($input, $values);
        foreach (['per_day' => [0, 250], 'gallery' => [1, 12], 'player_cat' => [0, PHP_INT_MAX], 'accessory_cat' => [0, PHP_INT_MAX]] as $key => [$min, $max]) {
            $number = filter_var($input[$key] ?? '', FILTER_VALIDATE_INT, ['options' => ['min_range' => $min, 'max_range' => $max]]);
            if ($number === false || (str_ends_with($key, '_cat') && $number && !(get_term($number, 'product_cat') instanceof \WP_Term))) {
                throw new RuntimeException('Kontrollera kategori, antal originalbilder och dagsgräns.');
            }
            $values[$key] = $number;
        }
        if ($values['ai'] && $plan && (!$values['chat_limit'] || !$values['per_day'])) {
            throw new RuntimeException('Ange hur många jobb med ChatGPT och Codex per månad och produkter per dag som tillåts.');
        }
        if ($values['ai'] && $codexImage && (!$values['codex_image_day'] || !$values['codex_image_limit'])) {
            throw new RuntimeException('Ange både en dagsgräns och en månadsgräns för bildjobb med Codex.');
        }
        if ($values['ai'] && $plan && $values['generate'] && !$codexImage
            && (!$values['limit'] || (defined('AZOM_MEKEDE_IMAGE_KEY') ? !self::configured('image') : empty($keys['image'])))) {
            throw new RuntimeException('Ange både en separat bildnyckel och en budget i USD, eller stäng av bildgenerering.');
        }
        if ($values['ai'] && $auth === 'api' && (!$values['limit'] || !$values['per_day']
            || (defined('AZOM_MEKEDE_TEXT_KEY') ? !self::configured('text') : empty($keys['text'])))) {
            throw new RuntimeException('Ange en nyckel, en månadsbudget och ett dagligt antal produkter innan du aktiverar AI.');
        }
        if ($values['auto'] && !$values['ai']) {
            throw new RuntimeException('Aktivera AI innan du startar automatisk utkastproduktion.');
        }
        $values['revision'] = bin2hex(random_bytes(16));
        update_option('azmk_sealed', $keys, false);
        update_option('azmk_settings', $values, false);
        self::refresh();
        if (self::get() != $values || get_option('azmk_sealed', []) !== $keys) {
            throw new RuntimeException('Inställningarna kunde inte verifieras. Kontrollera de sparade värdena innan du fortsätter.');
        }
        if ($previousRules !== $values['rules']) {
            Catalogue::remap($values['rules']);
        }
        Store::event('settings', 'Inställningar sparade. AI ' . ($values['ai'] ? 'på' : 'av') . ', automatik ' . ($values['auto'] ? 'på' : 'av') . '.');
        Worker::schedule();
    }

    public static function categories(): array
    {
        $terms = get_terms(['taxonomy' => 'product_cat', 'hide_empty' => false, 'fields' => 'id=>name']);
        return is_array($terms) ? $terms : [];
    }

    /** Map against the store's actual terms. Never create taxonomies or assume WordPress IDs. */
    public static function category(string $kind, string $brand = ''): int
    {
        $values = self::get();
        if ($brand === '') {
            $id = (int) $values[$kind === 'player' ? 'player_cat' : 'accessory_cat'];
            if ($id) {
                return $id;
            }
        }
        $wanted = mb_strtolower($brand) === 'volkswagen' ? 'vw' : mb_strtolower($brand);
        foreach (self::categories() as $id => $label) {
            $label = mb_strtolower(html_entity_decode((string) $label, ENT_QUOTES | ENT_HTML5, 'UTF-8'));
            if ($wanted !== '' && preg_match('~(?<![\pL\pN])' . preg_quote($wanted, '~') . '(?![\pL\pN])~u', $label)) {
                return (int) $id;
            }
            if ($wanted === '' && $label === ($kind === 'player' ? 'afspillere' : 'tilbehør')) {
                return (int) $id;
            }
        }
        return 0;
    }
}
