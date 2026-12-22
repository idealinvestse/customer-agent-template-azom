// The product/guide plugins own selection, focus, touch, zoom and URLs.
// Only animate the image that actually finished loading for the latest choice.
(() => {
    'use strict';
    const reduced = matchMedia('(prefers-reduced-motion: reduce)');
    const settings = getComputedStyle(document.documentElement);
    const value = (key, fallback) => parseFloat(settings.getPropertyValue('--azdk-' + key) || fallback);
    const active = new Set();
    reduced.addEventListener?.('change', () => {
        if (reduced.matches) active.forEach(animation => animation.cancel());
    });

    function play(element, frames, duration) {
        if (!duration || reduced.matches || document.hidden || !element.animate) return;
        const effect = element.animate(frames, {duration, easing:settings.getPropertyValue('--azdk-ease').trim() || 'cubic-bezier(.2,.7,.25,1)'});
        active.add(effect);
        effect.onfinish = effect.oncancel = () => active.delete(effect);
        return effect;
    }

    function watch(image) {
        let last = image.getAttribute('src');
        let animation;
        const container = image.parentElement?.tagName === 'PICTURE'
            ? image.parentElement.parentElement
            : image.parentElement;
        const error = document.createElement('span');
        error.className = 'azdk-photo-error';
        error.setAttribute('role', 'status');
        container?.append(error);

        // WebKit can substitute a square broken-image box despite aspect-ratio.
        // Read layout only on failure, and follow the active product breakpoint.
        function reserve() {
            const style = getComputedStyle(image);
            const [w, h = 1] = (style.aspectRatio || '').split('/').map(Number);
            const width = parseFloat(style.width);
            if (width > 0 && w > 0 && h > 0) {
                image.style.setProperty('--azdk-error-height', width * h / w + 'px');
            } else {
                image.style.removeProperty('--azdk-error-height');
            }
        }
        function clearError() {
            if (!image.hasAttribute('data-azdk-failed')) return;
            window.removeEventListener('resize', reserve);
            image.style.removeProperty('--azdk-error-height');
            image.removeAttribute('data-azdk-failed');
            error.textContent = '';
        }
        const begin = () => {
            animation?.cancel();
            clearError();
            image.toggleAttribute('data-azdk-pending', !image.complete);
        };
        new MutationObserver(begin).observe(image, {attributes:true, attributeFilter:['src','srcset']});

        function failure() {
            if (!image.complete || image.naturalWidth || !image.getAttribute('src')) return;
            // A missing WebP source must fall back to the <img>'s responsive srcset first.
            const picture = image.parentElement?.tagName === 'PICTURE' ? image.parentElement : null;
            const sources = picture ? picture.querySelectorAll('source') : [];
            if (sources.length) {
                sources.forEach(source => source.remove());
                return;
            }
            if (image.srcset && image.currentSrc !== image.src) {
                image.removeAttribute('srcset');
                return;
            }
            image.removeAttribute('data-azdk-pending');
            if (image.matches('.azp-main-img')) {
                reserve();
                window.addEventListener('resize', reserve, {passive:true});
            }
            image.setAttribute('data-azdk-failed', '');
            error.textContent = image.closest('[lang="nb"]') ? 'Bildet kunne ikke lastes.' : 'Billedet kunne ikke indlæses.';
        }
        image.addEventListener('error', failure);
        image.addEventListener('load', () => {
            if (!image.complete || !image.naturalWidth) return;
            image.removeAttribute('data-azdk-pending');
            clearError();
            const previous = last;
            last = image.getAttribute('src');
            if (previous === last) return;
            if (image.matches('.azp-main-img') && container.closest('.azp-gallery')?.querySelector('dialog[open]')) return;
            animation?.cancel();
            // A connector diagram must stay aligned with its marker at every frame.
            const frames = container.matches('.ag-diagram-sheet')
                ? [{opacity:.78}, {opacity:1}]
                : [{opacity:value('blend',.78), transform:'translateY(' + value('shift',3) + 'px)'}, {opacity:1, transform:'none'}];
            animation = play(image, frames, value(container.matches('.ag-diagram-sheet') ? 'diagram' : 'photo',155));
        });
        if (!image.complete && last) begin();
        if (image.complete && !image.naturalWidth && image.currentSrc) failure();
    }

    document.querySelectorAll('#azp-product .azp-main-img, #azp-product .azp-dialog img, #azig .ag-diagram-sheet img')
        .forEach(watch);

    // Emphasise the selected port in place. Never sweep across unrelated ports.
    const marker = document.querySelector('#azig .ag-diagram-sheet .ag-marker');
    if (marker) {
        let pulse;
        new MutationObserver(() => {
            pulse?.cancel();
            pulse = play(marker, [{scale:String(value('pulse',.84)), opacity:.7}, {scale:'1', opacity:1}], value('marker',140));
        }).observe(marker, {attributes:true, attributeFilter:['style']});
    }
})();
