<?php
namespace AzomDK\StorefrontControls;

defined('ABSPATH') || exit;

$script = <<<'JS'
(() => {
    // Keep the original JPEG/PNG candidates usable if a cached page outlives a WebP copy.
    document.addEventListener('error', event => {
        const img = event.target;
        if (img instanceof HTMLImageElement && img.matches('picture.azdk-card > img')
            && img.currentSrc.endsWith('.webp')) {
            img.parentElement.querySelector('source[type="image/webp"]')?.remove();
        }
    }, true);
    const narrow = matchMedia('not all and (min-width:992px)');
    const reduce = matchMedia('(prefers-reduced-motion: reduce)');
    const enabled = () => !reduce.matches && (narrow.matches ? __SMALL__ : __WIDE__);
    function setDuration(el, key, ms) {
        // Webflow reads the attribute on startup, then uses its jQuery component state.
        // Update just the time so a change of breakpoint preserves focus and slide index.
        el.dataset.duration = ms;
        const config = window.jQuery?.data?.(el, key)?.config;
        if (typeof config?.duration === 'number') config.duration = ms;
    }
    function timings() {
        const mobile = narrow.matches;
        const menu = enabled() ? (mobile ? __SMALL_MENU__ : __WIDE_MENU__) : 0;
        const slide = enabled() ? (mobile ? __SMALL_SLIDE__ : __WIDE_SLIDE__) : 0;
        for (const el of document.querySelectorAll('.nav02.w-nav[data-duration]')) setDuration(el, '.w-nav', menu);
        for (const el of document.querySelectorAll('.w-slider:is(.t06_slider,.slider-2)[data-duration]')) setDuration(el, '.w-slider', slide);
    }
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', timings, {once:true, capture:true});
    } else timings();
    narrow.addEventListener?.('change', timings);
    reduce.addEventListener?.('change', timings);
    if (typeof IntersectionObserver !== 'function') return;
    const root = document.documentElement;
    const backgrounds = new IntersectionObserver(entries => {
        for (const entry of entries) {
            if (!entry.isIntersecting) continue;
            entry.target.classList.add('azdk-near');
            backgrounds.unobserve(entry.target);
        }
    }, {rootMargin:'__MARGIN__px 0px'});
    function observe() {
        root.classList.remove('azdk-starting');
        if (deferEnabled) document.querySelectorAll('.c11, .bottom_newsletter_signup, .t06_slider').forEach(el => backgrounds.observe(el));
        if (!entryEnabled) return;
        const reveal = new IntersectionObserver(entries => {
            for (const entry of entries) {
                if (!entry.isIntersecting) continue;
                reveal.unobserve(entry.target);
                // Never hide content, queue a stagger, or replay on reverse scroll.
                if (enabled() && entry.boundingClientRect.top >= innerHeight * __TOP__) entry.target.classList.add('azdk-arrive');
            }
        });
        document.querySelectorAll('.card-product_wrapper-image, .c11_process_image, .c11_process_details, .features_azom_card_1, .features_azom_card_2, .features_azom_card_3')
            .forEach(el => reveal.observe(el));
    }
    if (document.readyState === 'loading') {
        root.classList.add('azdk-starting');
        document.addEventListener('DOMContentLoaded', observe, {once:true});
    } else {
        observe();
    }
    if (deferEnabled) root.classList.add('azdk-defer');
})();
JS;
$script = strtr($script, [
    '__SMALL__' => amount('mobile') ? 'true' : 'false',
    '__WIDE__' => amount('desktop') ? 'true' : 'false',
    '__SMALL_MENU__' => (string)duration('menu','mobile'),
    '__WIDE_MENU__' => (string)duration('menu','desktop'),
    '__SMALL_SLIDE__' => (string)duration('slider','mobile'),
    '__WIDE_SLIDE__' => (string)duration('slider','desktop'),
    '__TOP__' => (string)(amount('threshold') ? (100 - amount('threshold')) / 100 : 0),
    '__MARGIN__' => (string)amount('near'),
    'deferEnabled' => controls()['near']['on'] ? 'true' : 'false',
    'entryEnabled' => amount('entry') ? 'true' : 'false',
]);
wp_print_inline_script_tag($script, ['id' => HANDLE . '-viewport']);
