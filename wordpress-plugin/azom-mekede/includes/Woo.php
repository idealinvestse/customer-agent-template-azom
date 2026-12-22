<?php
declare(strict_types=1);

namespace Azom\Mekede;

use RuntimeException;
use WC_Product;
use WC_Product_Attribute;
use WC_Product_Simple;

defined('ABSPATH') || exit;

/** WooCommerce owns the catalog. Imports only create drafts, never refresh products in place. */
final class Woo
{
    private const SOURCE = '_azom_mekede_external_id';
    private const HASH = '_azom_mekede_source_hash';
    private const OWNER = 'azom_mekede_owner_';
    private const SEO = ['_azom_mekede_seo_title', '_azom_mekede_seo_description'];
    private const DRAFT_ONLY = 'Bara en produkt med status utkast kan publiceras här.';
    private const NATIVE_BLOCKED = 'Importutkast får bara publiceras efter granskning i produktimporten.';

    // A one-product, one-request permission. No POST field or product meta can turn it on.
    private static int $publishing = 0;

    public static function hooks(): void
    {
        add_filter('wp_insert_post_data', [self::class, 'guardPost'], PHP_INT_MAX, 2);
        add_action('woocommerce_before_product_object_save', [self::class, 'guardProduct'], PHP_INT_MAX);
        add_action('publish_future_post', [self::class, 'guardSchedule'], PHP_INT_MIN);
        add_filter('query', [self::class, 'guardDirectPublish'], PHP_INT_MIN);
        add_action('transition_post_status', [self::class, 'guardTransition'], PHP_INT_MIN, 3);
        add_filter('pre_get_document_title', [self::class, 'pageTitle']);
        add_action('wp_head', [self::class, 'pageDescription']);
        add_filter('aioseo_title', static fn($value) => self::aioseo($value, 'title', self::SEO[0]));
        add_filter('aioseo_description', static fn($value) => self::aioseo($value, 'description', self::SEO[1]));
    }

    private static function managed(int $id): bool
    {
        return $id > 0 && (get_option(self::OWNER . $id, false) !== false || metadata_exists('post', $id, self::SOURCE));
    }

    private static function status(int $id, string $next): string
    {
        if (in_array($next, ['draft', 'trash'], true)) {
            return $next;
        }
        if ($id > 0 && $next === 'publish' && (self::$publishing === $id || get_post_status($id) === 'publish')) {
            return 'publish';
        }
        return 'draft';
    }

    /** Includes classic, block, bulk and quick editors, REST, and scheduled/private changes. */
    public static function guardPost(array $data, array $post): array
    {
        $id = (int) ($post['ID'] ?? 0);
        if (($data['post_type'] ?? '') === 'product' && (isset($post['meta_input'][self::SOURCE]) || self::managed($id))) {
            $data['post_status'] = self::status($id, (string) ($data['post_status'] ?? ''));
        }
        return $data;
    }

    /** Woo's CPT store sometimes updates a post directly inside save_post. */
    public static function guardProduct(WC_Product $product): void
    {
        $id = $product->get_id();
        if (!self::managed($id) && !$product->get_meta(self::SOURCE, true, 'edit')) {
            return;
        }
        $status = self::status($id, (string) $product->get_status('edit'));
        $product->set_status($status);
        if ($status === 'draft') {
            $product->set_catalog_visibility('hidden');
        }
    }

    /** Handle old scheduled posts before core's check_and_publish_future_post runs. */
    public static function guardSchedule($post): void
    {
        $id = $post instanceof \WP_Post ? $post->ID : (int) $post;
        if ($id > 0 && get_post_type($id) === 'product' && get_post_status($id) === 'future' && self::managed($id)) {
            wp_update_post(['ID' => $id, 'post_status' => 'draft']);
            if ($post instanceof \WP_Post) {
                $post->post_status = 'draft';
            }
        }
    }

    /**
     * wp_publish_post() has no preflight filter and dispatches public hooks even on a failed UPDATE.
     * Stop only its one-column statement. Woo CRUD and wp_update_post use multi-column updates.
     */
    public static function guardDirectPublish($sql)
    {
        global $wpdb;
        if (!is_string($sql) || !str_starts_with($sql, 'UPDATE ')) {
            return $sql;
        }
        $prefix = "UPDATE `{$wpdb->posts}` SET `post_status` = 'publish' WHERE `ID` = ";
        if (str_starts_with($sql, $prefix) && preg_match("/\A'?([1-9][0-9]*)'?\z/", substr($sql, strlen($prefix)), $id)
            && self::managed((int) $id[1])) {
            throw new RuntimeException(self::NATIVE_BLOCKED);
        }
        return $sql;
    }

    /** Fallback for nonstandard data stores. Stop downstream publish hooks as well as restoring the draft. */
    public static function guardTransition(string $next, string $previous, \WP_Post $post): void
    {
        if ($post->post_type === 'product' && $next === 'publish' && $previous !== 'publish'
            && self::$publishing !== $post->ID && self::managed($post->ID)) {
            wp_update_post(['ID' => $post->ID, 'post_status' => 'draft']);
            throw new RuntimeException(self::NATIVE_BLOCKED);
        }
    }

    private static function requireWoo(string $externalId): void
    {
        if (!class_exists(WC_Product_Simple::class) || !function_exists('wc_get_product')) {
            throw new RuntimeException('Aktivera WooCommerce först.');
        }
        if (!preg_match('/\A[A-Za-z0-9_-]{1,64}\z/', $externalId)) {
            throw new RuntimeException('Källans produkt-ID är ogiltigt.');
        }
    }

    /** Keep draft creation and subsequent human actions on one lock per supplier product. */
    private static function locked(string $externalId, callable $work): mixed
    {
        self::requireWoo($externalId);
        return Store::lock('wc:' . $externalId, $work);
    }

    private static function sku(string $externalId): string
    {
        return 'AZ-DK-MK-' . strtoupper($externalId);
    }

    /** The independent, site-local owner record cannot be set by Woo REST meta_data or a product copy. */
    private static function owner(int $id, string $externalId): array
    {
        $owner = get_option(self::OWNER . $id, false);
        if ($id < 1 || get_post_type($id) !== 'product' || !is_array($owner)
            || ($owner['external_id'] ?? '') !== $externalId
            || get_post_meta($id, self::SOURCE, true) !== $externalId
            || ($owner['source_hash'] ?? '') !== get_post_meta($id, self::HASH, true)) {
            throw new RuntimeException('Kopplingen mellan källan och WooCommerce kan inte verifieras. Kontrollera produkten manuellt.');
        }
        return $owner;
    }

    private static function matches(array $query): array
    {
        return get_posts($query + [
            'post_type' => 'product',
            'post_status' => array_keys(get_post_stati()),
            'numberposts' => 2,
            'fields' => 'ids',
            'suppress_filters' => true,
            'cache_results' => false,
        ]);
    }

    public static function find(string $externalId): int
    {
        self::requireWoo($externalId);
        $ids = self::matches(['meta_key' => self::SOURCE, 'meta_value' => $externalId]);
        $skuId = (int) wc_get_product_id_by_sku(self::sku($externalId));
        if (count($ids) > 1 || ($skuId && $skuId !== (int) ($ids[0] ?? 0))) {
            throw new RuntimeException('Käll-ID eller artikelnummer används redan av en annan produkt. Kontrollera dubbletterna i WooCommerce.');
        }
        if (!$ids) {
            return 0;
        }
        $id = (int) $ids[0];
        self::owner($id, $externalId);
        return $id;
    }

    /** Plain data only. Even escaped square brackets can invoke a shortcode in the_content. */
    private static function plain(mixed $value): string
    {
        if (!is_scalar($value)) {
            return '';
        }
        $text = html_entity_decode((string) $value, ENT_QUOTES | ENT_HTML5, 'UTF-8');
        return str_replace(['[', ']'], ['(', ')'], sanitize_text_field($text));
    }

    private static function details(array $source, array $copy): array
    {
        $fields = [];
        $brand = self::plain($source['brand'] ?? '');
        $model = self::plain($source['model'] ?? '');
        $years = self::plain($source['years'] ?? '');
        $html = [];
        foreach (preg_split('/\R+/u', (string) ($copy['description'] ?? '')) ?: [] as $paragraph) {
            $paragraph = self::plain($paragraph);
            if ($paragraph !== '') {
                $html[] = '<p>' . esc_html($paragraph) . '</p>';
            }
        }
        if (!$html) {
            throw new RuntimeException('Lägg till en dansk produktbeskrivning först.');
        }
        $car = trim("$brand $model $years");
        if ($brand !== '' && $model !== '' && preg_match('~\A[\pL\pN +/.,()&–—-]+\z~u', $car)
            && preg_match('~\A[0-9 ,+./–—-]*\z~u', $years)) {
            // Separate lines also let Azom Bilfinder read the model without scanning technical data.
            $fields = ['Bilmærke' => $brand, 'Bilmodel' => $model, 'Årgang' => $years];
            $html[] = '<h2>Passer til</h2>';
            $html[] = '<p>' . esc_html($car) . '</p>';
            $html[] = '<p>Er du i tvivl om pasformen? Sammenlign bilens instrumentbræt og stik med produktbillederne, eller kontakt os inden bestilling.</p>';
        }
        $fields['AZOM-model'] = self::plain($copy['azom_model'] ?? '');
        $fields['Konfiguration'] = self::plain($copy['configuration'] ?? '');
        // Only localized specifications. Raw vendor rows can contain links, offers or wholesale prices.
        $specs = [];
        foreach (['Skærmstørrelse', 'Skærm', 'Skærmtype', 'Opløsning', 'Styresystem', 'Processor', 'RAM', 'Lagerplads',
            'Bluetooth', 'Wi-Fi', 'Tilslutning', 'Spænding', 'Effekt', 'Mål', 'Vægt'] as $label) {
            $value = self::plain($source['specs'][$label] ?? '');
            if ($value !== '' && mb_strlen($value) <= 120 && !preg_match('~(?:https?://|www\.|@|\b(?:USD|DKK|EUR|CNY|MEKEDE)\b|[$€¥])~iu', $value)) {
                $specs[$label] = $value;
            }
        }
        if ($specs) {
            $html[] = '<h2>Tekniske specifikationer</h2>';
            $html[] = '<ul>';
            foreach ($specs as $label => $value) {
                $html[] = '<li><strong>' . esc_html($label) . '</strong> ' . esc_html($value) . '</li>';
            }
            $html[] = '</ul>';
        }
        $attributes = [];
        foreach ($fields + $specs as $label => $value) {
            if ($value === '') {
                continue;
            }
            $attribute = new WC_Product_Attribute();
            $attribute->set_name($label);
            $attribute->set_options([str_replace('|', '/', $value)]);
            $attribute->set_position(count($attributes));
            $attribute->set_visible(true);
            $attribute->set_variation(false);
            $attributes[] = $attribute;
        }
        return [implode("\n", $html), $attributes];
    }

    /** Compare against our own rendering without parsing or flattening someone else's HTML. */
    public static function editorContent(array $source, array $copy): array
    {
        [$description, $attributes] = self::details($source, $copy);
        $values = [];
        foreach ($attributes as $attribute) {
            $values[$attribute->get_name()] = $attribute->get_options()[0];
        }
        return ['description' => $description, 'values' => $values];
    }

    private static function seoKeys(): array
    {
        return match (true) {
            defined('AIOSEO_VERSION') || function_exists('aioseo') => self::SEO,
            defined('WPSEO_VERSION') || class_exists('WPSEO_Meta') => ['_yoast_wpseo_title', '_yoast_wpseo_metadesc'],
            defined('RANK_MATH_VERSION') || class_exists('RankMath') => ['rank_math_title', 'rank_math_description'],
            defined('SEOPRESS_VERSION') => ['_seopress_titles_title', '_seopress_titles_desc'],
            default => self::SEO,
        };
    }

    /** AIOSEO stores explicit editor overrides in its own model. Never replace those or write its tables. */
    private static function overrides(int $id): ?array
    {
        if (!is_callable([\AIOSEO\Plugin\Common\Models\Post::class, 'getPost'])) {
            return null;
        }
        try {
            $model = \AIOSEO\Plugin\Common\Models\Post::getPost($id);
            if (!is_object($model)) {
                return null;
            }
            return ['title' => trim((string) $model->title), 'description' => trim((string) $model->description)];
        } catch (\Throwable) {
            return null;
        }
    }

    private static function aioseo(mixed $value, string $field, string $key): mixed
    {
        if (!is_singular('product')) {
            return $value;
        }
        $id = get_queried_object_id();
        if (!self::managed($id)) {
            return $value;
        }
        $overrides = self::overrides($id);
        if ($overrides === null || $overrides[$field] !== '') {
            return $value;
        }
        $custom = get_post_meta($id, $key, true);
        return is_string($custom) && $custom !== '' ? $custom : $value;
    }

    private static function fallbackSeo(string $key): string
    {
        if (!is_singular('product') || self::seoKeys() !== self::SEO || defined('AIOSEO_VERSION') || function_exists('aioseo')) {
            return '';
        }
        $id = get_queried_object_id();
        return self::managed($id) ? (string) get_post_meta($id, $key, true) : '';
    }

    public static function pageTitle(string $title): string
    {
        return $title !== '' ? $title : esc_html(self::fallbackSeo(self::SEO[0]));
    }

    public static function pageDescription(): void
    {
        $description = self::fallbackSeo(self::SEO[1]);
        if ($description !== '') {
            echo '<meta name="description" content="' . esc_attr($description) . '">' . "\n";
        }
    }

    /** Verify original uploads and generated covers against Media::attach, including file replacements. */
    private static function image(int $id, string $externalId): bool
    {
        if ($id < 1 || get_post_type($id) !== 'attachment' || get_post_status($id) === 'trash'
            || !wp_attachment_is_image($id) || !wp_get_attachment_url($id)) {
            return false;
        }
        $owner = get_post_meta($id, '_azmk_product', true);
        $digest = get_post_meta($id, '_azmk_image_digest', true);
        $origin = get_post_meta($id, '_azmk_origin', true);
        if ($owner === '' && $digest === '' && $origin === '') {
            return true; // A user-added image from the existing WooCommerce library.
        }
        if ($owner !== $externalId || !is_string($origin) || $origin === '' || !is_string($digest)) {
            return false;
        }
        $base = realpath(wp_get_upload_dir()['basedir']);
        $path = realpath((string) get_attached_file($id));
        if (!$base || !$path || !str_starts_with($path, $base . DIRECTORY_SEPARATOR)
            || !is_file($path) || !is_readable($path) || filesize($path) > AI::MAX_IMAGE_BYTES) {
            return false;
        }
        $hash = hash_file('sha256', $path);
        return $hash && hash_equals($digest, hash('sha256', $externalId . '|' . $origin . '|' . $hash));
    }

    /** Prepare only the editorial fields. A new draft and a reviewed replacement use the same mapping. */
    private static function content(WC_Product $product, array $source, array $copy, array $media, int $categoryId): array
    {
        $externalId = (string) $source['external_id'];
        $title = self::plain($copy['title'] ?? '');
        $short = self::plain($copy['short'] ?? '');
        $hash = (string) ($copy['source_hash'] ?? '');
        if ($title === '' || $short === '' || !preg_match('/\A[a-f0-9]{64}\z/', $hash)) {
            throw new RuntimeException('Kontrollera dansk titel, korttext och källunderlag före import.');
        }
        if (array_diff(self::matches(['title' => $title]), [$product->get_id()])) {
            throw new RuntimeException('En WooCommerce-produkt har redan samma namn. Granska den och välj ett unikt namn.');
        }
        $categories = [];
        foreach ([$categoryId, $copy['brand_category_id'] ?? 0] as $termId) {
            if ($termId === 0) {
                continue;
            }
            if (!is_int($termId) || $termId < 1 || !(get_term($termId, 'product_cat') instanceof \WP_Term)) {
                throw new RuntimeException('Välj en befintlig produktkategori i WooCommerce.');
            }
            $categories[$termId] = $termId;
        }
        foreach ($media as $image) {
            if (!is_int($image) || !self::image($image, $externalId)) {
                throw new RuntimeException('En produktbild saknas eller har ändrats. Kontrollera bildurvalet.');
            }
        }
        $images = array_values(array_unique($media));
        [$description, $attributes] = self::details($source, $copy);
        $product->set_name($title);
        if (!$product->get_id()) {
            $product->set_slug(sanitize_title($title));
        }
        $product->set_short_description(esc_html($short));
        $product->set_description($description);
        $product->set_attributes($attributes);
        if ($categories) {
            $product->set_category_ids(array_values($categories));
        }
        if ($images) {
            $product->set_image_id($images[0]);
            $product->set_gallery_image_ids(array_slice($images, 1));
        }
        $product->update_meta_data(self::HASH, $hash);
        $product->update_meta_data('_azom_mekede_url', esc_url_raw((string) ($source['url'] ?? ''), ['https']));
        $product->update_meta_data('_azom_mekede_kind', self::plain($source['kind'] ?? 'unknown'));
        [$seoTitle, $seoDescription] = self::seoKeys();
        $product->update_meta_data($seoTitle, self::plain($copy['seo_title'] ?? ''));
        $product->update_meta_data($seoDescription, self::plain($copy['seo_description'] ?? ''));
        return ['external_id' => $externalId, 'source_hash' => $hash, 'seo' => [$seoTitle, $seoDescription]];
    }

    public static function draft(array $source, array $copy, array $media, int $categoryId = 0): int
    {
        $externalId = (string) ($source['external_id'] ?? '');
        return self::locked($externalId, static function () use ($externalId, $source, $copy, $media, $categoryId): int {
            $id = self::find($externalId);
            if ($id) {
                if (get_post_status($id) === 'trash') {
                    throw new RuntimeException('Produkten ligger i papperskorgen. Återställ den i WooCommerce för att fortsätta.');
                }
                return $id;
            }
            $product = new WC_Product_Simple();
            $owner = self::content($product, $source, $copy, $media, $categoryId);
            $product->set_status('draft');
            $product->set_catalog_visibility('hidden');
            $product->set_sku(self::sku($externalId));
            $product->set_regular_price('');
            $product->set_sale_price('');
            $product->set_price('');
            $product->set_manage_stock(false);
            $product->set_stock_quantity('');
            $product->set_stock_status('outofstock');
            $product->set_backorders('no');

            // Seed the marker during insertion so even the first save_post hook sees a protected draft.
            $mark = static function (array $data) use ($product, $externalId): array {
                if (($data['post_name'] ?? '') === $product->get_slug('edit')) {
                    $data['post_status'] = 'draft';
                    $data['meta_input'][self::SOURCE] = $externalId;
                }
                return $data;
            };
            add_filter('woocommerce_new_product_data', $mark, PHP_INT_MAX);
            try {
                $id = (int) $product->save();
            } finally {
                remove_filter('woocommerce_new_product_data', $mark, PHP_INT_MAX);
            }
            if (!$id || get_post_status($id) !== 'draft' || get_post_meta($id, self::SOURCE, true) !== $externalId
                || !add_option(self::OWNER . $id, $owner, '', false) || self::find($externalId) !== $id) {
                throw new RuntimeException('Utkastet kunde inte verifieras. Kontrollera WooCommerce innan du försöker igen.');
            }
            return $id;
        });
    }

    /** Normalize without float conversion, rounding, stripping currency symbols or guessing thousands. */
    private static function amount(string $input): string
    {
        $input = str_replace(',', '.', trim($input));
        if (!preg_match('/\A(0|[1-9][0-9]{0,7})(?:\.([0-9]{1,2}))?\z/', $input, $parts)) {
            return '';
        }
        $price = $parts[1] . '.' . str_pad($parts[2] ?? '', 2, '0');
        return $price === '0.00' ? '' : $price;
    }

    private static function product(int $id, string $externalId): WC_Product
    {
        self::requireWoo($externalId);
        self::owner($id, $externalId);
        $product = wc_get_product($id);
        if (!$product || !$product->is_type('simple') || $product->get_id() !== $id) {
            throw new RuntimeException('Hittar ingen enkel WooCommerce-produkt för det här utkastet.');
        }
        return $product;
    }

    private static function discountsOrBackorders(WC_Product $product): bool
    {
        return $product->get_backorders('edit') !== 'no' || $product->get_sale_price('edit') !== ''
            || $product->get_date_on_sale_from('edit') || $product->get_date_on_sale_to('edit');
    }

    public static function inspect(int $id, string $externalId): array
    {
        return self::snapshot(self::product($id, $externalId), $externalId);
    }

    private static function stockStatus(int $stock): string
    {
        return $stock > abs((float) get_option('woocommerce_notify_no_stock_amount', 0)) ? 'instock' : 'outofstock';
    }

    private static function snapshot(WC_Product $product, string $externalId): array
    {
        $id = $product->get_id();
        $owner = self::owner($id, $externalId);
        $seo = self::overrides($id);
        $quantity = $product->get_stock_quantity('edit');
        $stock = $product->get_manage_stock('edit') && preg_match('/\A(?:0|[1-9][0-9]{0,7})\z/', (string) $quantity)
            ? (int) $quantity : null;
        $attributes = [];
        foreach ($product->get_attributes('edit') as $attribute) {
            $options = array_values($attribute->get_options());
            $simple = $attribute->get_visible() && !$attribute->get_id() && !$attribute->get_variation() && count($options) === 1;
            $attributes[$attribute->get_name()] = $simple ? (string) $options[0] : null;
        }
        $cover = (int) $product->get_image_id('edit');
        $snapshot = [
            'id' => $id,
            'external_id' => $externalId,
            'source_hash' => $owner['source_hash'],
            'status' => (string) $product->get_status('edit'),
            'visibility' => $product->get_catalog_visibility('edit'),
            'title' => $product->get_name('edit'),
            'slug' => $product->get_slug('edit'),
            'short' => $product->get_short_description('edit'),
            'description' => $product->get_description('edit'),
            'seo_title' => ($seo['title'] ?? '') ?: (string) get_post_meta($id, $owner['seo'][0], true),
            'seo_description' => ($seo['description'] ?? '') ?: (string) get_post_meta($id, $owner['seo'][1], true),
            'sku' => $product->get_sku('edit'),
            'configuration' => $attributes['Konfiguration'] ?? '',
            'attributes' => $attributes,
            'alt' => $cover ? (string) get_post_meta($cover, '_wp_attachment_image_alt', true) : '',
            'alt_editable' => $cover && get_post_meta($cover, '_azmk_product', true) === $externalId,
            'seo_locked' => ['seo_title' => !empty($seo['title']), 'seo_description' => !empty($seo['description'])],
            'price' => (string) $product->get_regular_price('edit'),
            'currency' => (string) get_option('woocommerce_currency'),
            'stock' => $stock,
            'stock_status' => $product->get_stock_status('edit'),
            'discounts_or_backorders' => self::discountsOrBackorders($product),
            'image_id' => $cover,
            'gallery_ids' => array_values(array_map('intval', $product->get_gallery_image_ids('edit'))),
            'category_ids' => array_values(array_map('intval', $product->get_category_ids('edit'))),
        ];
        $blockers = [];
        if ($snapshot['status'] !== 'draft') {
            $blockers[] = self::DRAFT_ONLY;
        }
        if ($snapshot['currency'] !== 'DKK') {
            $blockers[] = 'Butikens basvaluta måste vara DKK.';
        }
        if (get_option('woocommerce_manage_stock', 'yes') !== 'yes') {
            $blockers[] = 'Aktivera lagerhantering i WooCommerce.';
        }
        $price = self::amount($snapshot['price']);
        if ($price === '' || $price !== self::amount((string) $product->get_price('edit'))) {
            $blockers[] = 'Ange ett ordinarie pris i DKK som är högre än noll.';
        }
        if ($stock === null) {
            $blockers[] = 'Ange lagersaldo i hela enheter. Skriv 0 om produkten är slut.';
        } elseif ($snapshot['stock_status'] !== self::stockStatus($stock)) {
            $blockers[] = 'Lagerstatus och antal stämmer inte överens. Spara lagersaldot på nytt.';
        }
        if ($price !== '' && $stock !== null && ($owner['commercial'] ?? null) !== [$price, $stock]) {
            $blockers[] = 'Bekräfta aktuellt pris och lagersaldo genom att spara dem här.';
        }
        if (self::discountsOrBackorders($product)) {
            $blockers[] = 'Stäng av restorder och ta bort eventuellt kampanjpris före första publicering.';
        }
        if ($product->get_virtual('edit') || $product->get_downloadable('edit') || $product->get_post_password('edit') !== '') {
            $blockers[] = 'Produkten ska vara fysisk och utan lösenordsskydd.';
        }
        if ($snapshot['sku'] === '' || $snapshot['title'] === '' || trim(wp_strip_all_tags($snapshot['short'])) === ''
            || trim(wp_strip_all_tags($snapshot['description'])) === '') {
            $blockers[] = 'Kontrollera artikelnummer, titel, korttext och beskrivning i WooCommerce.';
        }
        if ($snapshot['seo_title'] === '' || $snapshot['seo_description'] === '') {
            $blockers[] = 'Kontrollera SEO-titel och metabeskrivning.';
        }
        if ($snapshot['slug'] === '' || wp_unique_post_slug($snapshot['slug'], $id, 'publish', 'product', 0) !== $snapshot['slug']) {
            $blockers[] = 'Ange en unik produktlänk i WooCommerce.';
        }
        $images = [];
        foreach (array_merge([$snapshot['image_id']], $snapshot['gallery_ids']) as $image) {
            if (!self::image($image, $externalId)) {
                $blockers[] = 'Välj en giltig huvudbild och kontrollera att galleribilderna finns kvar och är oförändrade.';
                break;
            }
            $images[] = [
                get_post_meta($image, '_wp_attached_file', true), get_post_meta($image, '_wp_attachment_image_alt', true),
                get_post_meta($image, '_azmk_image_digest', true),
            ];
        }
        // Bind review to what the product actually contains, including edits that don't touch post_modified.
        $data = $product->get_data();
        unset($data['meta_data'], $data['date_created'], $data['date_modified'], $data['status'], $data['catalog_visibility']);
        $data['attributes'] = array_map(static fn(WC_Product_Attribute $attr) => $attr->get_data(), $product->get_attributes('edit'));
        // Woo normalizes some invalid values on read. Bind the stored commercial data as well.
        foreach (['_sku', '_regular_price', '_price', '_sale_price', '_sale_price_dates_from', '_sale_price_dates_to',
            '_tax_class', '_tax_status', '_stock', '_stock_status', '_manage_stock', '_backorders', '_product_attributes',
            '_azom_mekede_url', '_azom_mekede_kind'] as $key) {
            $data['stored'][$key] = get_post_meta($id, $key, false);
        }
        // Only status and visibility may change at publication. Verify all other reviewed values again after save.
        $content = $snapshot;
        unset($content['status'], $content['visibility']);
        $encoded = wp_json_encode([$content, $owner, $images, $data]);
        if (!$encoded) {
            throw new RuntimeException('Kunde inte verifiera produktens innehåll. Kontrollera utkastet i WooCommerce.');
        }
        $snapshot['content_hash'] = hash('sha256', $encoded);
        $snapshot['blockers'] = $blockers;
        $snapshot['hash'] = hash('sha256', Store::json([$snapshot['content_hash'], $snapshot['status'], $snapshot['visibility'], $blockers]));
        return $snapshot;
    }

    /** The caller checks the action-specific nonce, upstream source version and explicit approval. */
    private static function editable(int $id, string $externalId, string $expectedHash, bool $publish = false): array
    {
        if (($_SERVER['REQUEST_METHOD'] ?? '') !== 'POST' || !current_user_can('manage_woocommerce')
            || !current_user_can('edit_post', $id) || ($publish && !current_user_can('publish_products'))) {
            throw new RuntimeException('Du saknar behörighet att ändra produkten.');
        }
        if (self::find($externalId) !== $id || get_post_status($id) !== 'draft') {
            throw new RuntimeException('Kopplingen eller produktens status har ändrats. Ladda om sidan.');
        }
        $product = self::product($id, $externalId);
        $snapshot = self::snapshot($product, $externalId);
        if ($snapshot['status'] !== 'draft' || !hash_equals($snapshot['hash'], $expectedHash)) {
            throw new RuntimeException('Utkastet har ändrats. Ladda om sidan och granska den nya versionen.');
        }
        return [$product, $snapshot];
    }

    /** Compare persisted values with the proposed edit, including the commercial fields we must preserve. */
    private static function editValues(WC_Product $product, bool $includeCommercial = true): array
    {
        $categories = array_map('intval', $product->get_category_ids('edit'));
        sort($categories);
        $attributes = [];
        foreach (array_filter($product->get_attributes('edit')) as $attribute) {
            $attributes[$attribute->get_name()] = $attribute->get_data();
        }
        ksort($attributes);
        $values = [
            $product->get_name('edit'), $product->get_slug('edit'), $product->get_short_description('edit'),
            $product->get_description('edit'), $attributes, $categories, (int) $product->get_image_id('edit'),
            array_values(array_map('intval', $product->get_gallery_image_ids('edit'))), $product->get_sku('edit'),
        ];
        return !$includeCommercial ? $values : array_merge($values, [
            $product->get_regular_price('edit'), $product->get_price('edit'),
            $product->get_sale_price('edit'), $product->get_manage_stock('edit'), $product->get_backorders('edit'),
            $product->get_stock_quantity('edit'), $product->get_stock_status('edit'),
        ]);
    }

    private static function clearEditCache(int $id, array $media): void
    {
        wp_cache_delete(self::OWNER . $id, 'options');
        clean_post_cache($id);
        if (class_exists(\WC_Cache_Helper::class)) {
            \WC_Cache_Helper::invalidate_cache_group('product_' . $id);
        }
        foreach ($media as $image) {
            wp_cache_delete($image, 'posts');
            wp_cache_delete($image, 'post_meta');
        }
    }

    /**
     * The queue lock cannot serialize native WP and Woo saves. Acquire row locks before the
     * first non-locking read, then reload the reviewed version rather than using a cached object.
     */
    private static function transaction(array $before, array $additionalImages, callable $write): void
    {
        global $wpdb;
        $id = $before['id'];
        $media = array_unique(array_filter(array_merge([$before['image_id']], $before['gallery_ids'], $additionalImages)));
        foreach ($media as $image) {
            if (!is_int($image) || $image < 1) {
                throw new RuntimeException('Kontrollera bildurvalet före ändringen.');
            }
        }
        // A nontransactional table could leave a partially changed product after an error.
        $tables = [$wpdb->posts, $wpdb->postmeta, $wpdb->options, $wpdb->term_relationships,
            $wpdb->term_taxonomy, $wpdb->wc_product_meta_lookup];
        $ready = $wpdb->get_var($wpdb->prepare(
            "SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE()
             AND ENGINE = 'InnoDB' AND TABLE_NAME IN (%s,%s,%s,%s,%s,%s)", ...$tables
        ));
        if ((int) $ready !== count($tables) || $wpdb->query('START TRANSACTION') === false) {
            throw new RuntimeException('Utkastet är oförändrat. Kontrollera att databasen stöder transaktioner på WooCommerce-tabellerna.');
        }
        try {
            $locked = (int) $wpdb->get_var($wpdb->prepare(
                "SELECT ID FROM {$wpdb->posts} WHERE ID=%d AND post_type='product' AND post_status='draft' FOR UPDATE", $id
            ));
            if ($locked !== $id) {
                throw new RuntimeException('Produktens status har ändrats. Ladda om sidan.');
            }
            $ids = array_merge([$id], $media);
            $slots = implode(',', array_fill(0, count($ids), '%d'));
            $locks = [
                $wpdb->prepare("SELECT ID FROM {$wpdb->posts} WHERE ID IN ($slots) ORDER BY ID FOR UPDATE", ...$ids),
                $wpdb->prepare("SELECT meta_id FROM {$wpdb->postmeta} WHERE post_id IN ($slots) FOR UPDATE", ...$ids),
                $wpdb->prepare("SELECT r.term_taxonomy_id FROM {$wpdb->term_relationships} r
                    INNER JOIN {$wpdb->term_taxonomy} t ON t.term_taxonomy_id=r.term_taxonomy_id
                    WHERE r.object_id=%d FOR UPDATE", $id),
                $wpdb->prepare("SELECT product_id FROM {$wpdb->wc_product_meta_lookup} WHERE product_id=%d FOR UPDATE", $id),
                $wpdb->prepare("SELECT option_id FROM {$wpdb->options} WHERE option_name=%s FOR UPDATE", self::OWNER . $id),
            ];
            foreach ($locks as $sql) {
                if ($wpdb->query($sql) === false) {
                    throw new RuntimeException('Kunde inte låsa produktens uppgifter. Försök igen om en stund.');
                }
            }
            self::clearEditCache($id, $media);
            $product = self::product($id, $before['external_id']);
            if (!hash_equals($before['hash'], self::snapshot($product, $before['external_id'])['hash'])) {
                throw new RuntimeException('Utkastet har ändrats. Ladda om sidan och granska den nya versionen.');
            }
            $write($product, $media);
            if ($wpdb->query('COMMIT') === false) {
                throw new RuntimeException('Ändringen kunde inte verifieras. Kontrollera produkten i WooCommerce.');
            }
        } catch (\Throwable $error) {
            $wpdb->query('ROLLBACK');
            if ($error instanceof RuntimeException && $error->getFile() === __FILE__) {
                throw $error;
            }
            throw new RuntimeException('Kunde inte spara ändringen. Kontrollera utkastet i WooCommerce.');
        } finally {
            self::clearEditCache($id, $media);
        }
    }

    /** A manual edit only owns the named fields that actually changed in the reviewed form. */
    private static function patch(WC_Product $product, array $owner, array $source, array $copy, array $edits): void
    {
        if ($owner['source_hash'] !== ($copy['source_hash'] ?? '')) {
            throw new RuntimeException('Källversionen har ändrats. Granska underlaget igen.');
        }
        if (isset($edits['title'])) {
            $title = self::plain($copy['title']);
            if ($title === '' || array_diff(self::matches(['title' => $title]), [$product->get_id()])) {
                throw new RuntimeException('Kontrollera att det nya produktnamnet är unikt i WooCommerce.');
            }
            $product->set_name($title);
        }
        if (isset($edits['short'])) {
            $product->set_short_description(esc_html(self::plain($copy['short'])));
        }
        foreach (['seo_title', 'seo_description'] as $index => $key) {
            if (isset($edits[$key])) {
                $product->update_meta_data($owner['seo'][$index], self::plain($copy[$key]));
            }
        }
        if (!isset($edits['description']) && empty($edits['attributes'])) {
            return;
        }
        [$description, $attributes] = self::details($source, $copy);
        if (isset($edits['description'])) {
            $product->set_description($description);
        }
        if (empty($edits['attributes'])) {
            return;
        }
        // Woo indexes attributes by sanitized name. Never let a label collision delete an unrelated field.
        $merged = [];
        $positions = [];
        $next = 0;
        foreach ($product->get_attributes('edit') as $attribute) {
            $name = $attribute->get_name();
            $position = (int) $attribute->get_position();
            $next = max($next, $position + 1);
            if (isset($edits['attributes'][$name])) {
                $positions[$name] = $position;
            } else {
                $merged[sanitize_title($name)] = $attribute;
            }
        }
        foreach ($attributes as $attribute) {
            $name = $attribute->get_name();
            if (!isset($edits['attributes'][$name])) {
                continue;
            }
            $key = sanitize_title($name);
            if (isset($merged[$key])) {
                throw new RuntimeException('En annan egenskap använder namnet ' . $name . '. Kontrollera den i WooCommerce.');
            }
            $attribute->set_position($positions[$name] ?? $next++);
            $merged[$key] = $attribute;
        }
        $product->set_attributes(array_values($merged));
    }

    /**
     * Human decisions only. A complete proposal replaces the reviewed content. A manual edit
     * supplies a field list computed by Editor on the server from the nonce-bound version.
     */
    public static function apply(int $id, string $externalId, string $expectedHash, array $source, array $copy, array $media, int $categoryId = 0, ?array $edits = null): void
    {
        if ((string) ($source['external_id'] ?? '') !== $externalId) {
            throw new RuntimeException('Underlaget hör till en annan produkt.');
        }
        self::locked($externalId, static function () use ($id, $externalId, $expectedHash, $source, $copy, $media, $categoryId, $edits): void {
            [, $before] = self::editable($id, $externalId, $expectedHash);
            self::transaction($before, $media, static function (WC_Product $product, array $images) use ($id, $externalId, $source, $copy, $media, $categoryId, $edits): void {
                $owner = self::owner($id, $externalId);
                if ($edits === []) {
                    // A confirmation without changed fields must not run unrelated Woo save hooks.
                    return;
                }
                if ($edits === null) {
                    $owner = self::content($product, $source, $copy, $media, $categoryId) + $owner;
                } else {
                    self::patch($product, $owner, $source, $copy, $edits);
                }
                $owner['revision'] = ($owner['revision'] ?? 0) + 1;
                $expected = self::editValues($product);
                $seo = array_map(static fn($key) => (string) $product->get_meta($key, true, 'edit'), $owner['seo']);
                $cover = (int) $product->get_image_id('edit');
                $alt = ($edits === null || isset($edits['alt'])) ? self::plain($copy['alt'] ?? '') : '';
                $editAlt = $cover && $alt !== '' && get_post_meta($cover, '_azmk_product', true) === $externalId;
                $expectedAlt = $editAlt ? $alt : ($cover ? get_post_meta($cover, '_wp_attachment_image_alt', true) : '');
                $product->save();
                if ($editAlt) {
                    update_post_meta($cover, '_wp_attachment_image_alt', $alt);
                }
                update_option(self::OWNER . $id, $owner, false);
                self::clearEditCache($id, $images);
                $stored = self::product($id, $externalId);
                if ($stored->get_status('edit') !== 'draft' || self::editValues($stored) !== $expected
                    || self::owner($id, $externalId) !== $owner
                    || ($cover && get_post_meta($cover, '_wp_attachment_image_alt', true) !== $expectedAlt)
                    || get_post_meta($id, $owner['seo'][0], true) !== $seo[0]
                    || get_post_meta($id, $owner['seo'][1], true) !== $seo[1]) {
                    throw new RuntimeException('Ändringen kunde inte verifieras. Kontrollera utkastet i WooCommerce.');
                }
            });
        });
    }

    /** Both the single-product editor and the bulk preview accept exactly these DKK and stock values. */
    public static function parseCommercial(string $price, string $stock): array
    {
        $price = self::amount($price);
        $stock = trim($stock);
        if ($price === '' || !preg_match('/\A(?:0|[1-9][0-9]{0,7})\z/', $stock)) {
            throw new RuntimeException('Ange ett positivt pris i DKK med högst två decimaler och ett helt lagersaldo från 0. Utelämna tusentalsavgränsare.');
        }
        return ['price' => $price, 'stock' => (int) $stock];
    }

    public static function commercial(int $id, string $externalId, string $expectedHash, string $price, string $stock): void
    {
        ['price' => $price, 'stock' => $quantity] = self::parseCommercial($price, $stock);
        self::locked($externalId, static function () use ($id, $externalId, $expectedHash, $price, $quantity): void {
            [, $before] = self::editable($id, $externalId, $expectedHash);
            self::transaction($before, [], static function (WC_Product $product, array $images) use ($id, $externalId, $price, $quantity): void {
                $owner = self::owner($id, $externalId);
                if (get_option('woocommerce_currency') !== 'DKK' || get_option('woocommerce_manage_stock', 'yes') !== 'yes') {
                    throw new RuntimeException('Kontrollera att WooCommerce använder DKK och har lagerhantering aktiverad.');
                }
                if (self::discountsOrBackorders($product)) {
                    throw new RuntimeException('Kontrollera restorder och kampanjpris i WooCommerce innan du sparar.');
                }
                $expected = self::editValues($product, false);
                $product->set_regular_price($price);
                $product->set_price($price);
                $product->set_manage_stock(true);
                $product->set_stock_quantity($quantity);
                $product->save();
                // Explicit zero and an automatically initialized Woo quantity must never be confused.
                $owner['commercial'] = [$price, $quantity];
                update_option(self::OWNER . $id, $owner, false);
                self::clearEditCache($id, $images);
                $stored = self::product($id, $externalId);
                $after = self::snapshot($stored, $externalId);
                if ($after['status'] !== 'draft' || $after['currency'] !== 'DKK' || self::editValues($stored, false) !== $expected
                    || self::amount($after['price']) !== $price || $after['stock'] !== $quantity
                    || self::amount((string) $stored->get_price('edit')) !== $price || self::discountsOrBackorders($stored)
                    || $after['stock_status'] !== self::stockStatus($quantity) || self::owner($id, $externalId) !== $owner) {
                    throw new RuntimeException('WooCommerce kunde inte bekräfta pris och lager. Kontrollera utkastet.');
                }
            });
        });
    }

    /** The caller supplies the current generated candidate from the saved job, never from a form. */
    public static function cover(int $id, string $externalId, string $expectedHash, int $attachmentId, int $generatedId = 0): void
    {
        self::locked($externalId, static function () use ($id, $externalId, $expectedHash, $attachmentId, $generatedId): void {
            [, $before] = self::editable($id, $externalId, $expectedHash);
            $images = array_unique(array_merge([$before['image_id']], $before['gallery_ids']));
            $candidate = $generatedId > 0 && $generatedId === $attachmentId
                && get_post_meta($generatedId, '_azmk_origin', true) === 'generated'
                && get_post_meta($generatedId, '_azmk_product', true) === $externalId;
            if ((!$candidate && !in_array($attachmentId, $images, true)) || !self::image($attachmentId, $externalId)) {
                throw new RuntimeException('Välj en bild från utkastet eller dess aktuella studioförslag.');
            }
            // Studio alternatives stay in the review record, never in the customer-facing gallery.
            $gallery = array_values(array_filter($images, static fn(int $image): bool =>
                $image > 0 && $image !== $attachmentId && get_post_meta($image, '_azmk_origin', true) !== 'generated'
            ));
            if ($attachmentId === $before['image_id'] && $gallery === $before['gallery_ids']) {
                return;
            }
            self::transaction($before, [$attachmentId], static function (WC_Product $product, array $media) use ($id, $externalId, $attachmentId, $gallery, $candidate): void {
                if (!self::image($attachmentId, $externalId) || ($candidate && (get_post_meta($attachmentId, '_azmk_origin', true) !== 'generated'
                    || get_post_meta($attachmentId, '_azmk_product', true) !== $externalId))) {
                    throw new RuntimeException('Kontrollera den valda bilden i utkastet.');
                }
                $product->set_image_id($attachmentId);
                $product->set_gallery_image_ids($gallery);
                $expected = self::editValues($product);
                $product->save();
                self::clearEditCache($id, $media);
                $stored = self::product($id, $externalId);
                if ($stored->get_status('edit') !== 'draft' || self::editValues($stored) !== $expected) {
                    throw new RuntimeException('Kunde inte bekräfta bildvalet. Granska galleriet i WooCommerce.');
                }
            });
        });
    }

    public static function publish(int $id, string $externalId, string $expectedHash): void
    {
        self::locked($externalId, static function () use ($id, $externalId, $expectedHash): void {
            if (!Settings::publishing()) {
                throw new RuntimeException('Publicering är avstängd. Kontrollera inställningarna för importen.');
            }
            [, $before] = self::editable($id, $externalId, $expectedHash, true);
            if ($before['blockers']) {
                throw new RuntimeException(implode(' ', $before['blockers']));
            }
            self::transaction($before, [], static function (WC_Product $product, array $images) use ($id, $externalId, $before): void {
                Settings::refresh();
                if (!Settings::publishing()) {
                    throw new RuntimeException('Publicering är avstängd. Kontrollera inställningarna för importen.');
                }
                $product->set_catalog_visibility('visible');
                $product->set_status('publish');
                self::$publishing = $id;
                try {
                    $product->save();
                } finally {
                    self::$publishing = 0;
                }
                self::clearEditCache($id, $images);
                $after = self::inspect($id, $externalId);
                if ($after['status'] !== 'publish' || get_post_status($id) !== 'publish' || $after['visibility'] !== 'visible'
                    || $after['blockers'] !== [self::DRAFT_ONLY] || !hash_equals($before['content_hash'], $after['content_hash'])) {
                    throw new RuntimeException('Publiceringen kunde inte verifieras. Kontrollera produkten i WooCommerce innan du gör något mer.');
                }
            });
        });
    }
}
