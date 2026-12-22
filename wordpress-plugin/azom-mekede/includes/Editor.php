<?php
declare(strict_types=1);

namespace Azom\Mekede;

use RuntimeException;

defined('ABSPATH') || exit;

final class Editor
{
    public const VEHICLE = ['brand' => ['Bilmärke', 50], 'model' => ['Bilmodell', 85], 'years' => ['Årsmodell', 40]];
    public const FIELDS = [
        'title' => ['Produkttitel', 180], 'short' => ['Kort beskrivning', 600],
        'description' => ['Beskrivning', 5000], 'seo_title' => ['SEO-titel', 85],
        'seo_description' => ['Metabeskrivning', 180], 'alt' => ['Bildbeskrivning', 175],
        'configuration' => ['Konfiguration som ska säljas', 120],
    ];
    public const SPECS = ['Skærmstørrelse', 'Skærmtype', 'Skærm', 'Effekt', 'Opløsning', 'Styresystem', 'Processor', 'RAM',
        'Lagerplads', 'Bluetooth', 'Wi-Fi', 'Tilslutning', 'Spænding', 'Mål', 'Vægt'];
    private const CAR_ATTRIBUTES = ['brand' => 'Bilmærke', 'model' => 'Bilmodel', 'years' => 'Årgang'];

    private static function plain(mixed $raw, int $max, bool $multi = false): string
    {
        if (!is_string($raw) || mb_strlen($raw) > $max || preg_match('~[<>\[\]]|https?://|www\.|\bsk-[a-zA-Z0-9_-]{10,}~iu', $raw)) {
            throw new RuntimeException('Använd vanlig text utan kod eller länkar och håll dig inom fältens längdgränser.');
        }
        return $multi ? sanitize_textarea_field($raw) : sanitize_text_field($raw);
    }

    private static function field(string $key, mixed $raw): string
    {
        [$name, $max] = self::FIELDS[$key];
        if ($key === 'configuration' && is_string($raw)) {
            // Woo separates options with |. Persist the same single option in both stores.
            $raw = str_replace('|', '/', html_entity_decode($raw, ENT_QUOTES | ENT_HTML5, 'UTF-8'));
        }
        $value = self::plain($raw, $max, $key === 'description');
        if ($key === 'configuration' && $value === '0') {
            throw new RuntimeException('Ange ett verkligt utförande som konfiguration, eller lämna fältet tomt tills du har valt.');
        }
        if ($key !== 'configuration' && $value === '') {
            throw new RuntimeException('Fyll i fältet ' . $name . '.');
        }
        if ($key === 'title' && !preg_match('/^AZOM\b/u', $value)) {
            throw new RuntimeException('Börja produktnamnet med AZOM.');
        }
        return $value;
    }

    private static function spec(string $key, mixed $raw): string
    {
        $value = self::plain($raw, 90);
        if (preg_match('~(?:@|\b(?:USD|DKK|EUR|CNY|MEKEDE)\b|[$€¥])~iu', $value)) {
            throw new RuntimeException('Kontrollera ' . $key . '. Ange ett kort tekniskt värde utan pris eller leverantörsuppgifter.');
        }
        return str_replace('|', '/', $value);
    }

    /** The same plain-text allowlist applies to the screen editor and a local editorial brief. */
    public static function copy(array $input): array
    {
        $copy = [];
        foreach (self::FIELDS as $key => $_) {
            $copy[$key] = self::field($key, $input[$key] ?? '');
        }
        $copy['extracted_specs'] = [];
        foreach (self::SPECS as $key) {
            $value = self::spec($key, $input['specs'][$key] ?? '');
            if ($value !== '') {
                $copy['extracted_specs'][$key] = $value;
            }
        }
        return $copy;
    }

    /** Import only a reviewed, bounded brief supplied on standard input. No URL, file path or model selection. */
    public static function brief(array $item, string $json): array
    {
        if (strlen($json) > 6291456 || $item['state'] !== 'new' || $item['wc_id']) {
            throw new RuntimeException('Välj en ny, okopplad produkt och högst 6 MB underlag.');
        }
        $data = Store::unpack($json);
        if (($data['external_id'] ?? null) !== $item['external_id'] || ($data['source_hash'] ?? null) !== $item['source_hash']) {
            throw new RuntimeException('Underlagets källversion eller produktnummer stämmer inte.');
        }
        $copy = self::copy($data);
        $copy['route'] = 'editorial';
        $copy['warnings'] = [];
        $warnings = array_map(static fn($v) => self::plain($v, 255), array_slice($data['warnings'] ?? [], 0, 6));
        $generated = 0;
        if (!empty($data['studio_jpeg_or_png'])) {
            $bytes = base64_decode($data['studio_jpeg_or_png'], true);
            if (!$bytes || !$item['source']['gallery']) {
                throw new RuntimeException('Bildförslaget saknar ett bildoriginal.');
            }
            $generated = Media::attach(Media::clean($bytes), $item['external_id'], 'generated', $copy['alt']);
            $warnings[] = 'Externt AI-bildförslag. Kontrollera mått, skärm och fästen mot originalet.';
        }
        return compact('copy', 'generated', 'warnings') + ['source_hash' => $item['source_hash']];
    }

    /** One server-side baseline for the rendered form and the POST comparison. */
    public static function draft(array $item, array $woo): array
    {
        $copy = $item['work']['copy'];
        $source = Studio::source($item);
        $rendered = Woo::editorContent($source, $copy);
        $values = ['description' => $copy['description'], 'alt' => $woo['alt'], 'configuration' => $woo['configuration']];
        foreach (['title', 'short', 'seo_title', 'seo_description'] as $key) {
            $values[$key] = html_entity_decode(wp_strip_all_tags($woo[$key]), ENT_QUOTES | ENT_HTML5, 'UTF-8');
        }
        $readonly = [];
        foreach ($woo['seo_locked'] as $key => $locked) {
            if ($locked) {
                $readonly[$key] = 'Styrs av All in One SEO. Redigera värdet där.';
            }
        }
        if (!$woo['alt_editable']) {
            $readonly['alt'] = $woo['image_id'] ? 'Den här bilden är delad. Redigera bildtexten i mediebiblioteket.'
                : 'Välj en huvudbild för att redigera bildtexten.';
        }
        $conflicts = [];
        if ($woo['description'] !== $rendered['description']) {
            $conflicts['description'] = 'Beskrivningen i WooCommerce skiljer sig från studions version. '
                . 'Ändrad brödtext, passform eller specifikation bygger om hela beskrivningen, inklusive formatering.';
        }
        if ($woo['short'] !== esc_html($values['short'])) {
            $conflicts['short'] = 'Korttexten i WooCommerce har egen formatering. En ändring i det fältet ersätter den med vanlig text.';
        }
        $attributes = ['series' => 'AZOM-model', 'configuration' => 'Konfiguration'];
        foreach (self::CAR_ATTRIBUTES as $key => $name) {
            $attributes["vehicle[$key]"] = $name;
        }
        foreach (self::SPECS as $key) {
            $attributes["specs[$key]"] = $key;
        }
        foreach ($attributes as $field => $name) {
            $expected = $rendered['values'][$name] ?? '';
            $stored = array_key_exists($name, $woo['attributes']) ? $woo['attributes'][$name] : '';
            if ($stored !== $expected) {
                $actual = $stored === null ? 'dold egenskap eller flera värden' : ($stored === '' ? 'saknas' : $stored);
                $conflicts[$field] = $name . ' i WooCommerce är ”' . $actual . '”. Studions värde är ”'
                    . ($expected === '' ? 'saknas' : $expected) . '”.';
            }
        }
        return compact('values', 'source', 'conflicts', 'readonly');
    }

    /** Browsers post textarea line endings as CRLF even when the studio stored LF. */
    private static function changed(mixed $value, string $previous): bool
    {
        if (!is_string($value)) {
            throw new RuntimeException('Ett redigeringsfält saknas. Läs om utkastet och kontrollera uppgifterna.');
        }
        return str_replace(["\r\n", "\r"], "\n", $value) !== str_replace(["\r\n", "\r"], "\n", $previous);
    }

    public static function edit(array $item, string $hash, array $input): void
    {
        $work = $item['work'];
        if (!in_array($item['state'], ['draft', 'review', 'changed'], true) || !empty($work['proposed'])
            || !$item['wc_id'] || ($work['source_hash'] ?? '') !== $item['source_hash']) {
            throw new RuntimeException('Granska det nya underlaget innan du redigerar utkastet.');
        }
        $woo = Woo::inspect((int) $item['wc_id'], $item['external_id']);
        if (!hash_equals($woo['hash'], $hash) || $woo['status'] !== 'draft' || $woo['source_hash'] !== $item['source_hash']) {
            throw new RuntimeException('Utkastet har ändrats. Ladda om sidan och granska den nya versionen.');
        }
        ['values' => $values, 'source' => $source, 'conflicts' => $conflicts, 'readonly' => $readonly] = self::draft($item, $woo);
        $copy = $work['copy'];
        $edits = $changed = [];
        foreach (self::FIELDS as $key => [$name]) {
            if (!self::changed($input[$key] ?? null, $values[$key])) {
                continue;
            }
            if (isset($readonly[$key])) {
                throw new RuntimeException($readonly[$key]);
            }
            $copy[$key] = self::field($key, $input[$key]);
            $changed[$key] = $name;
            if ($key === 'configuration') {
                $edits['attributes']['Konfiguration'] = true;
            } else {
                $edits[$key] = true;
            }
        }
        if (self::changed($input['series'] ?? null, $item['series'])) {
            $changed['series'] = 'AZOM-serie';
            $edits['attributes']['AZOM-model'] = true;
            $copy['azom_model'] = $work['series'] = Settings::series($input['series']);
            $work['series_override'] = true;
        }
        foreach (self::VEHICLE as $key => [$name, $max]) {
            if (!self::changed($input['vehicle'][$key] ?? null, $source[$key] ?? '')) {
                continue;
            }
            $value = self::plain($input['vehicle'][$key], $max);
            $allowed = $key === 'years' ? '~\A[0-9 ,+./–—-]*\z~u' : '~\A[\pL\pN +/.,()&–—-]*\z~u';
            if (!preg_match($allowed, $value)) {
                throw new RuntimeException('Kontrollera fältet ' . $name . ' för vald konfiguration.');
            }
            $changed["vehicle[$key]"] = $name;
            $edits['attributes'][self::CAR_ATTRIBUTES[$key]] = $edits['description'] = true;
            $work['vehicle'][$key] = $source[$key] = $value;
        }
        if (isset($changed['vehicle[brand]']) || isset($changed['vehicle[model]']) || isset($changed['vehicle[years]'])) {
            if (($source['brand'] === '') !== ($source['model'] === '') || ($source['years'] !== '' && $source['model'] === '')) {
                throw new RuntimeException('Ange både bilmärke och bilmodell. Lämna alla tre fält tomma vid universell passform.');
            }
        }
        foreach (self::SPECS as $key) {
            if (!self::changed($input['specs'][$key] ?? null, $source['specs'][$key] ?? '')) {
                continue;
            }
            $value = self::spec($key, $input['specs'][$key]);
            $changed["specs[$key]"] = $key;
            $edits['attributes'][$key] = $edits['description'] = true;
            if ($value !== '') {
                $source['specs'][$key] = $value;
            } else {
                unset($source['specs'][$key]);
            }
            unset($copy['spec_sources'][$key]);
            $work['manual_specs'] = true;
            $copy['extracted_specs'] = $source['specs'];
        }
        $affected = array_intersect_key($conflicts, $changed + $edits);
        if ($affected && ($input['replace_conflicts'] ?? '') !== '1') {
            throw new RuntimeException('En egen WooCommerce-ändring skulle ersättas. ' . reset($affected)
                . ' Jämför och godkänn ersättningen separat eller återställ fältet.');
        }
        // Confirming a configuration already entered in Woo must also update the studio's publication check.
        if (!isset($changed['configuration']) && ($copy['configuration'] ?? '') !== $woo['configuration']) {
            $copy['configuration'] = self::field('configuration', $woo['configuration']);
        }
        if ($changed) {
            $copy['route'] = 'manual';
        }
        $copy['source_hash'] = $item['source_hash'];
        Woo::apply((int) $item['wc_id'], $item['external_id'], $hash, $source, $copy, [], 0, $edits);
        $work['copy'] = $copy;
        $pending = $item['state'] === 'changed';
        Store::save($item, ['work' => $work, 'state' => $pending ? 'changed' : 'draft',
            'note' => $pending ? $item['note'] : 'Utkastet är manuellt granskat.',
            'series' => isset($changed['series']) ? $work['series'] : $item['series']]);
        Store::event('edit', $changed ? 'Sparade fält – ' . implode(', ', $changed) . '.' : 'Utkastet granskat utan fältändringar.', (int) $item['id']);
    }
}
