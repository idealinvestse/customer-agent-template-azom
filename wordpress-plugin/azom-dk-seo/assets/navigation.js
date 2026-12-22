(() => {
    'use strict';
    function showLinkedTerms() {
        const hash = window.location.hash;
        if (hash !== '#personoplysninger' && hash !== '#leveringsvilkaar') return;
        const panel = document.querySelector(hash === '#personoplysninger'
            ? 'details[data-azdk-privacy]' : 'details.azdk-terms#leveringsvilkaar');
        if (panel) panel.open = true;
    }
    showLinkedTerms();
    window.addEventListener('hashchange', showLinkedTerms);

    const trigger = document.querySelector('.nav02_search [aria-controls="azdk-site-search"]');
    const panel = document.getElementById('azdk-site-search');
    const field = panel?.querySelector('input[type="search"][name="s"]');
    if (!trigger || !field || !panel) return;

    // Webflow owns the drawer animation. Follow its actual size, including a change of viewport.
    let open = false;
    let requested = false;
    const sync = () => {
        const expanded = panel.getBoundingClientRect().height > 2;
        if (expanded !== open || trigger.getAttribute('aria-expanded') !== String(expanded)) {
            trigger.setAttribute('aria-expanded', String(expanded));
            open = expanded;
        }
        panel.inert = !expanded;
        if (expanded && requested) {
            requested = false;
            field.focus({ preventScroll: true });
        }
    };
    trigger.addEventListener('click', () => {
        requested = !open;
        requestAnimationFrame(sync);
    });
    trigger.addEventListener('keydown', event => {
        if (event.key !== 'Enter' && event.key !== ' ') return;
        event.preventDefault();
        if (!event.repeat) trigger.click();
    });
    document.addEventListener('keydown', event => {
        if (event.key !== 'Escape' || !open || event.defaultPrevented) return;
        if (!panel.contains(document.activeElement) && document.activeElement !== trigger) return;
        event.preventDefault();
        trigger.click();
        trigger.focus({ preventScroll: true });
    });
    if ('ResizeObserver' in window) {
        new ResizeObserver(sync).observe(panel);
    } else {
        new MutationObserver(sync).observe(panel, { attributes: true, attributeFilter: ['style', 'class'] });
    }
    sync();
})();
