<?php
namespace AzomDK\StorefrontControls;

defined('ABSPATH') || exit;

/**
 * The exported front page references the Norwegian origin in several breakpoints.
 * Match each preload to its CSS rule. Never point at a missing local derivative.
 */
function prepare_hero(array $uploads): void {
    $folder = '/2026/01/';
    $dir = $uploads['basedir'] . $folder;
    $base = $uploads['baseurl'] . $folder;
    $present = static fn(string $file): bool =>
        is_file($dir . $file) && is_readable($dir . $file) && filesize($dir . $file) > 0;
    if (!$present('background.jpg') ||
        strtolower((string) wp_parse_url($base, PHP_URL_HOST)) !== strtolower((string) wp_parse_url(home_url(), PHP_URL_HOST))) {
        return;
    }

    $variants = [
        '(width <= 426px) and (resolution < 1.5dppx)' => 'background-768x749.jpg',
        '(426px < width <= 1024px) and (resolution < 1.5dppx)' => 'background-1024x998.jpg',
        '(width <= 767px) and (resolution >= 1.5dppx), (1024px < width <= 1536px) and (resolution < 1.5dppx)' => 'background-1536x1498.jpg',
        '(767px < width <= 1536px) and (resolution >= 1.5dppx), (1536px < width <= 2048px)' => 'background-2048x1997.jpg',
        '(width > 2048px)' => 'background.jpg',
    ];
    $rules = [];
    $fallback = 'background.jpg';
    foreach (array_reverse($variants, true) as $media => $file) {
        if ($present($file)) $fallback = $file;
        $url = $base . $fallback;
        $rules[$url][] = $media;
    }
    $css = '';
    $preloads = [];
    foreach ($rules as $url => $queries) {
        $media = implode(', ', $queries);
        $preloads[] = ['href' => $url, 'as' => 'image', 'media' => $media, 'fetchpriority' => 'high'];
        $css .= '@media ' . $media . '{.home .h01.header_1_container-copy{background-image:var(--azdk-tint,linear-gradient(transparent,transparent)),url('
            . wp_json_encode(esc_url_raw($url), JSON_HEX_TAG | JSON_UNESCAPED_SLASHES) . ')}}';
    }
    add_filter('wp_preload_resources', static fn($links) => array_merge($links, $preloads));
    add_action('wp_enqueue_scripts', static function () use ($css) {
        wp_add_inline_style(HANDLE, $css);
    }, 101);
}
