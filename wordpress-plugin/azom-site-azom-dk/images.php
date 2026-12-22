<?php
namespace AzomDK\StorefrontControls;

use WP_HTML_Tag_Processor as Tags;

defined('ABSPATH') || exit;

final class Images {
    private const RASTER = '/\.(?:jpe?g|png|webp|avif)$/iD';
    // The exported grid has one, two, three and four columns at these breakpoints.
    private const CARD_SIZES = '(max-width: 479px) 92vw, (max-width: 767px) 45vw, (max-width: 991px) 31vw, (max-width: 1416px) 24vw, 340px';
    private const PRODUCT_SIZES = '(max-width: 520px) calc(100vw - 46px), (max-width: 724px) 94vw, (max-width: 900px) 680px, (max-width: 1320px) 46vw, 620px';
    private const BADGES = [
        'images/TrustBadge_Product-1.png' => [309, 132],
        'images/TrustBadge_Product-2.png' => [280, 132],
        'images/TrustBadge_Product-3.png' => [268, 132],
    ];
    private const LOCAL_ICONS = [
        'https://uploads-ssl.webflow.com/5ea7cf3a99f15297bfbe4b76/5ebd239df100a77d616f31a4_Azom_Icon_Hollow.svg' => 'Azom_Icon_Hollow.svg',
        'https://uploads-ssl.webflow.com/5ea7cf3a99f15297bfbe4b76/5f0f726fc3c890fd4e4ebc76_icons8-ok-notification.svg' => 'icons8-ok-notification.svg',
    ];
    // Display boxes for the otherwise unsized assets in this export. Existing
    // width/height take precedence. The same file can appear at several sizes.
    private const BOXES = [
        'icons8-denmark_1icons8-denmark.png' => [24, 24],
        'icons8-norway_1icons8-norway.png' => [24, 24],
        'icons8-usa_1icons8-usa.png' => [24, 24],
        'icons8-sweden.svg' => [24, 24],
        'icons8-customer.svg' => [28, 28],
        'Azom_Icon_Hollow.svg' => [48, 48],
        'Azom_Logo_Green.svg' => [120, 31],
        'icons8-right_1.svg' => [24, 24],
        'next-1.svg' => [24, 24],
        'Step_01_Azom_Car_Stereo_Players.png' => [439, 425],
        'Step_2_Azom_Car_Stereo_Players.png' => [654, 404],
        'icons8-electrical.svg' => [80, 80],
        'icons8-ok-notification.svg' => [24, 24],
        'commerce-and-shopping.svg' => [18, 18],
        'stars.svg' => [16, 15],
        'icons8-web_application_firewall.svg' => [80, 80],
        'icons8-android_os.svg' => [50, 50],
        'icons8-ios_logo.svg' => [50, 50],
        'icons8-guarantee.svg' => [80, 80],
        'icons8-connect.svg' => [18, 18],
        'McAfee_Light.svg' => [96, 34],
        'Pricerunner_Light.svg' => [96, 37],
        'Postnord_DHL_Light.svg' => [127, 50],
        'HB_SEB_Light.svg' => [82, 50],
        'Nordea_Swedbank_Light.svg' => [96, 47],
        'Azom_Logo_With_Icon_Gradients_1.2.svg' => [130, 37],
        'icons8-buy.svg' => [42, 36],
        'icons8-shopping_cart_1.svg' => [32, 32],
        'icons8-estimate.svg' => [24, 24],
        'icons8-checkout_1.svg' => [32, 32],
        'icons8-box_important.svg' => [64, 64],
        'Azom_Player_Car_Stereo_Design.png' => [926, 342],
        'about1.jpg' => [1000, 1000],
        'about2.jpg' => [1000, 1000],
        '3.jpg' => [1000, 1000],
        'icons8-camera_addon.svg' => [32, 32],
        'icons8-expand_arrow.svg' => [16, 16],
        '5edc4ea4f4be91e10e8af368_plus.svg' => [24, 24],
        '5f72762b36fc0b718e7e32e8_Car_Player_Azom_9.png' => [1067, 728],
    ];
    private const DEFER = [
        'payment_option_image', 'cl02_logo_img', 'bottom_logo_signup', 'footer-icon-contact',
        'social-link-title-icon', 'c11_image_01', 'c11_image_shadow', 'c11_image_03',
        'image-56', 'image-57', 't06_star', 'features_azom_2_card_icon_new',
        'features_azom_1_card_icon_new_special', 'image_check_features2', 'image_check_mid',
        'image_check_features2-copy', 'image-41', 'image-tem', 'image-team-second',
        'image-team-third', 'image_contact', 'minicart_empty_icon1', 'mini-cart-logo',
        'icon-button', 'banner-icon', 'banner-exit', 'image-46', 'button-icon', 'faq01_icon',
    ];
    // Disconnect only decorative Webflow effects. Keep menu, search, slider,
    // banner dismissal, FAQ and the fixed navigation container under theme control.
    private const DECORATIVE = [
        'collection-item__card-product', 'logo_image_2', 'logo-image', 'c11_title_wrap',
        'c11_process_details', 'c11_process_image', 'azom_player_image1', 't06_title',
        't06_h3', 't06_mask', 'features_azom_card_1', 'features_azom_card_2',
        'features_azom_card_3', 'newletter_text_bottom', 'bottom_signup', 'f01_title',
        'social-footer', 'f01_social_wrap', 'f04_bottom_wrap', 'logo_bottom_signup',
        'copyright_bottom_text',
    ];

    private array $ids = [];
    private array $sources = [];
    private array $covers = [];
    private array $icons = [];

    public function __construct(private string $theme, private string $uploads, private bool $catalog) {}

    public function collect(): void {
        if (!$this->uploads) return;
        add_filter('wp_get_attachment_url', [$this, 'remember'], 100, 2);
        add_filter('post_thumbnail_id', [$this, 'featured']);
        add_filter('woocommerce_product_get_image_id', [$this, 'featured']);
        add_action('wp_footer', [$this, 'prepare_sources'], PHP_INT_MAX);
    }

    // A cached product can supply a thumbnail ID without resolving the URL again.
    public function featured($id) {
        if (is_numeric($id) && $id > 0) $this->ids[(int) $id] ??= null;
        return $id;
    }

    /** Observe URLs WordPress already resolves, without a URL-to-ID query per card. */
    public function remember($url, $id) {
        if ($this->uploads && is_string($url) && str_starts_with($url, $this->uploads)
            && preg_match(self::RASTER, $url) && $id > 0) {
            $this->ids[(int) $id] = $url;
        }
        return $url;
    }

    private static function usable(mixed $image): bool {
        return is_array($image) && is_string($image['file'] ?? null) && preg_match(self::RASTER, $image['file'])
            && is_numeric($image['width'] ?? null) && (int) $image['width'] > 0
            && is_numeric($image['height'] ?? null) && (int) $image['height'] > 0;
    }

    /** Resolve metadata before Core's output handler, where plugin hooks cannot start buffers. */
    public function prepare_sources(): void {
        remove_filter('wp_get_attachment_url', [$this, 'remember'], 100);
        remove_filter('post_thumbnail_id', [$this, 'featured']);
        remove_filter('woocommerce_product_get_image_id', [$this, 'featured']);
        if (!$this->ids) return;
        update_meta_cache('post', array_keys($this->ids));
        $product = is_singular('product');
        $check_covers = amount('webp') && ($this->catalog || $product || is_front_page())
            && function_exists('Azom\Product\cover_srcset');
        foreach ($this->ids as $id => $observed) {
            $meta = wp_get_attachment_metadata($id);
            if (!self::usable($meta)) continue;
            $url = $this->uploads . $meta['file'];
            if ($observed !== null && $url !== $observed) continue;
            // An interrupted thumbnail rebuild can leave partial rows. Core needs
            // file, width and height on each one, even if it won't match the ratio.
            $meta['sizes'] = is_array($meta['sizes'] ?? null) ? array_filter($meta['sizes'], self::usable(...)) : [];
            $width = (int) $meta['width'];
            $height = (int) $meta['height'];
            $set = amount('responsive') ? wp_calculate_image_srcset([$width, $height], $url, $meta, $id) : false;
            $card_set = $set ? self::card_sources($set, $meta) : false;
            $this->sources[$url] = [$width, $height, $set, $card_set];
            // Reuse only existing, smaller, dimension-checked product copies.
            // The product plugin validates source file stamps and never encodes on GET.
            if ($check_covers && $card_set && $width >= 300 && preg_match('/\.(?:png|jpe?g)$/iD', $url)) {
                try {
                    $cover = \Azom\Product\cover_srcset(['attachment' => $id, 'srcset' => $card_set]);
                    if ($cover && $cover !== $card_set) $this->covers[$url] = $cover;
                } catch (\Throwable) {
                    // A missing derivative or an incompatible optional plugin leaves the original set.
                }
            }
            $large = $meta['sizes']['large'] ?? [];
            if ($product && $large && amount('responsive')) {
                $large_url = dirname($url) . '/' . basename($large['file']);
                $this->sources[$large_url] = [(int) $large['width'], (int) $large['height'],
                    wp_calculate_image_srcset([(int) $large['width'], (int) $large['height']], $large_url, $meta, $id)];
            }
        }
    }

    /**
     * Only trim Core's width candidates for small catalogue tiles. A 345 CSS-px
     * tile at 3x otherwise jumps from 1024 to e.g. 1627px. Keep the unmodified
     * source when a near-3x alternative is missing. Some PNG sizes are larger
     * on disk than the next resolution up, so skip them if byte counts are known.
     */
    private static function card_sources(string $set, array $meta): string {
        $files = array_column($meta['sizes'] ?? [], 'filesize', 'file');
        $files[basename($meta['file'])] = $meta['filesize'] ?? 0;
        $candidates = [];
        $bytes = [];
        foreach (explode(', ', $set) as $candidate) {
            if (!preg_match('/^(\S+) ([1-9]\d*)w$/D', $candidate, $m)) return $set;
            $width = (int) $m[2];
            $candidates[$width] = $candidate;
            $bytes[$width] = (int) ($files[basename($m[1])] ?? 0);
        }
        // A stale full-size byte count must not suppress medium_large (2x)
        // or large (3x). Cap first, then prune only redundant smaller sizes.
        $cap = amount('cap');
        if ($cap && isset($candidates[$cap])) {
            $candidates = array_filter($candidates, static fn($w) => $w <= $cap, ARRAY_FILTER_USE_KEY);
        }
        krsort($candidates);
        $best = PHP_INT_MAX;
        foreach ($candidates as $width => $candidate) {
            if ($bytes[$width] <= 0) continue;
            if ($width < 768 && $bytes[$width] >= $best) unset($candidates[$width]);
            $best = min($best, $bytes[$width]);
        }
        return count($candidates) > 1 ? implode(', ', $candidates) : $set;
    }

    private static function dimensions(Tags $tags, int $width, int $height): void {
        $w = (int) $tags->get_attribute('width');
        $h = (int) $tags->get_attribute('height');
        if (!$w) $tags->set_attribute('width', $h ? max(1, (int) round($h * $width / $height)) : $width);
        if (!$h) $tags->set_attribute('height', $w ? max(1, (int) round($w * $height / $width)) : $height);
    }

    private static function defer(Tags $tags): void {
        if (!amount('lazy')) return;
        if ($tags->get_attribute('fetchpriority') === 'high' || $tags->get_attribute('loading') === 'eager') return;
        $tags->set_attribute('loading', 'lazy');
        if (!$tags->get_attribute('decoding')) $tags->set_attribute('decoding', 'async');
    }

    private function image(Tags $tags, array $classes, int &$first, bool $old_gallery): void {
        $src = $tags->get_attribute('src');
        if (!is_string($src) || $tags->get_attribute('data-src') !== null
            || $tags->get_attribute('data-lazy-src') !== null || $tags->get_attribute('data-srcset') !== null) return;
        if ($src === '') {
            if (isset($classes['wrapper-image__img']) && !$tags->get_attribute('srcset')) {
                $tags->remove_attribute('src');
                $tags->set_attribute('hidden', true);
            } elseif (isset($classes['list-menu-item_image']) && !$tags->get_attribute('srcset')) {
                // This export emits an empty icon when a term has no thumbnail.
                // Leave the text link and its slot intact if a script sets src later.
                $tags->remove_attribute('src');
            }
            return;
        }
        if (isset($classes['azp-main-img'])) {
            // Version 1.1 updates src alone. An initial srcset would pin the wrong
            // slide if scripts are blocked or the theme's handler runs on its own.
            if (amount('responsive') && !$old_gallery && !$tags->get_attribute('srcset') && !empty($this->sources[$src][2])) {
                $tags->set_attribute('sizes', self::PRODUCT_SIZES);
                $tags->set_attribute('srcset', $this->sources[$src][2]);
            }
            if (!$tags->get_attribute('decoding')) $tags->set_attribute('decoding', 'async');
            return;
        }
        if (isset($classes['azp-extra-img'])) {
            self::defer($tags);
            if ($tags->get_attribute('loading') === 'lazy' && $tags->get_attribute('srcset')) {
                $tags->set_attribute('sizes', 'auto, (max-width: 900px) 41vw, 180px');
            }
            return;
        }
        $card = isset($classes['wrapper-image__img']);
        $menu = isset($classes['list-menu-item_image']);
        $legacy = isset($classes['product-images']);
        if ($card || $menu || $legacy) {
            $primary = $legacy && isset($classes['current']) && !isset($classes['old']);
            if (!$primary && !($card && $first)) self::defer($tags);
            if ($card && $first) --$first;
            if (!isset($this->sources[$src])) return;
            [$width, $height, $set] = $this->sources[$src];
            if ($card) $set = $this->sources[$src][3] ?? $set;
            self::dimensions($tags, $width, $height);
            // Legacy thumbnails share the slide's CSS background. Reuse that
            // response and never pin the optional lightbox to another candidate.
            if ($legacy) return;
            if (amount('responsive') && $set && !$tags->get_attribute('srcset')) {
                $sizes = $menu ? '32px' : self::CARD_SIZES;
                $tags->set_attribute('srcset', $set);
                if (!$tags->get_attribute('sizes')) {
                    $tags->set_attribute('sizes', ($tags->get_attribute('loading') === 'lazy' ? 'auto, ' : '') . $sizes);
                }
            }
            return;
        }
        if (isset($classes['trustbadge-product'], self::BADGES[$src])) {
            $tags->set_attribute('src', $this->theme . basename($src));
            self::dimensions($tags, ...self::BADGES[$src]);
            self::defer($tags);
            return;
        }
        if (isset(self::LOCAL_ICONS[$src])) {
            // Reuse the exact URL (including the theme's cache key) from the header.
            $icon = self::LOCAL_ICONS[$src];
            $src = $this->icons[$icon] ?? $this->theme . $icon;
            $tags->set_attribute('src', $src);
        }
        if (!str_starts_with($src, $this->theme) && !str_starts_with($src, 'https://uploads-ssl.webflow.com/')) return;
        $file = basename(explode('?', $src, 2)[0]);
        if (in_array($file, self::LOCAL_ICONS, true) && explode('?', $src, 2)[0] === $this->theme . $file) {
            $this->icons[$file] = $src;
        }
        if (isset($classes['payment_option_image'])) {
            self::dimensions($tags, 53, 32);
        } elseif (isset(self::BOXES[$file])) {
            self::dimensions($tags, ...self::BOXES[$file]);
        }
        if (array_intersect(self::DEFER, array_keys($classes)) ||
            (!$classes && isset(self::BOXES[$file]) && str_starts_with($file, 'icons8-'))) {
            self::defer($tags);
        }
    }

    public function enhance(string $html): string {
        if (!str_contains($html, '<img') || !str_contains($html, 'nav02')) return $html;
        $tags = new Tags($html);
        $wrap = $this->covers && !str_contains($html, 'data-azdk-slot');
        $slots = [];
        $card_link = false;
        $effects = array_flip(self::DECORATIVE);
        $first = $this->catalog ? amount('eager') : 0;
        $old_gallery = str_contains($html, 'azp-thumbs');
        $visited = 0;
        while ($tags->next_tag()) {
            // Core walks the outstanding edits on each token. Flush bounded
            // batches so header edits do not slow every tag in a long guide.
            if (++$visited % 16 === 0) $tags->get_updated_html();
            $tag = $tags->get_tag();
            $img = $tag === 'IMG';
            $direct_card = $img && $card_link;
            $card_link = $wrap && $tag === 'A' && $tags->has_class('card-product_wrapper-image');
            $effect = $tags->get_attribute('data-w-id') !== null;
            $timed = $tags->get_attribute('data-duration') !== null;
            if (!$img && !$effect && !$timed) continue;
            $classes = array_fill_keys(iterator_to_array($tags->class_list()), true);
            if ($timed && isset($classes['w-slider']) && (isset($classes['t06_slider']) || isset($classes['slider-2']))) {
                $tags->set_attribute('data-duration', (string)duration('slider','desktop'));
                $tags->set_attribute('data-easing', 'ease-out-quad');
            }
            if ($timed && isset($classes['nav02'], $classes['w-nav'])) {
                $tags->set_attribute('data-duration', (string)duration('menu','mobile'));
            }
            if ($effect && array_intersect_key($classes, $effects)) {
                $tags->remove_attribute('data-w-id');
                if ($tags->get_attribute('style') === 'opacity:0') $tags->remove_attribute('style');
            }
            if (!$img) continue;
            $candidate = $direct_card && isset($classes['wrapper-image__img'])
                && $tags->get_attribute('srcset') === null;
            $this->image($tags, $classes, $first, $old_gallery);
            if (!$candidate) continue;
            $url = $tags->get_attribute('src');
            if (!is_string($url) || !isset($this->covers[$url]) || !$tags->get_attribute('srcset')) continue;
            $tags->set_attribute('data-azdk-slot', (string) count($slots));
            $slots[] = '<picture class="azdk-card"><source type="image/webp" srcset="'
                . esc_attr($this->covers[$url]) . '" sizes="' . esc_attr((string) $tags->get_attribute('sizes')) . '">';
        }
        $updated = $tags->get_updated_html();
        if (!$slots) return $updated;

        // The HTML API can edit attributes but cannot insert siblings. Only wrap
        // processor-marked, standalone card images immediately before the link
        // closes. Quoted '>' and '<' in product names are part of the attribute.
        $result = preg_replace_callback(
            '~<img data-azdk-slot="([0-9]+)"((?:[^"\'<>]++|"[^"]*+"|\'[^\']*+\')*+>)(?=\s*</a>)~i',
            static fn($m) => $slots[(int) $m[1]] . '<img' . $m[2] . '</picture>',
            $updated
        ) ?? $updated;
        return preg_replace('~ data-azdk-slot="[0-9]+"~', '', $result) ?? $result;
    }
}
