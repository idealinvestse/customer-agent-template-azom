// Read-only live checks in an empty browser. No saved login, cart POST, order or email.
'use strict';
const assert = require('node:assert/strict');
const [enable, browserName, version, ids, mode = 'layout'] = process.argv.slice(2);
if (
    !['layout', 'touch', 'images', 'fallback'].includes(mode) ||
    enable !== '--live-azom-dk' ||
    !['chromium', 'webkit', 'firefox'].includes(browserName) ||
    !/^\d+\.\d+\.\d+$/.test(version) ||
    !/^\d+(,\d+)*$/.test(ids)
) {
    throw Error('Use an approved live run with --live-azom-dk chromium 1.5.3 9464,7718 layout');
}
const pw = require('playwright-core');
const sizes = [
    [320, 568],
    [360, 740],
    [375, 667],
    [390, 844],
    [412, 915],
    [430, 932],
    [520, 780],
    [667, 375],
    [844, 390],
    [768, 1024],
    [900, 1080],
    [901, 620],
    [1024, 768],
    [1440, 900],
    [1920, 1080],
];
const origin = 'https://azom.dk';
const cookieHost = 'https://cdn-cookieyes.com';
const allowRead = new Set([origin, cookieHost, 'https://fonts.googleapis.com', 'https://fonts.gstatic.com']);
// Firefox supports touch events and narrow viewports but Playwright's isMobile switch is not available there.
const mobile = browserName !== 'firefox';
const imageTest = mode === 'images' || mode === 'fallback';
const coverPath = '/wp-content/uploads/azom-produktsida/';
const run = async () => {
    const browser = await pw[browserName].launch({ headless: true });
    const results = [];
    try {
        const context = await browser.newContext({
            viewport: { width: 390, height: 844 },
            deviceScaleFactor: imageTest ? 2 : 1,
            hasTouch: true,
            locale: 'da-DK',
            isMobile: mobile,
            serviceWorkers: 'block',
        });
        await context.route('**/*', (route) => {
            const req = route.request(),
                u = new URL(req.url());
            if (
                !allowRead.has(u.origin) ||
                req.method() !== 'GET' ||
                (mode === 'fallback' && u.pathname.startsWith(coverPath)) ||
                u.searchParams.has('add-to-cart') ||
                u.searchParams.has('remove_item') ||
                u.searchParams.has('wc-ajax') ||
                (req.isNavigationRequest() && u.origin !== origin)
            )
                return route.abort();
            return route.continue();
        });
        for (const id of ids.split(',').map(Number)) {
            const p = await context.newPage();
            p.setDefaultTimeout(7500);
            const errors = [];
            const result = { id, browserName, version, tests: 0, docks: 0, errors };
            p.on('pageerror', (err) => {
                if (/azom-produktsida/.test(err.stack || ''))
                    errors.push(['script', err.name, err.message.slice(0, 100)]);
            });
            try {
                const res = await p.goto(origin + '/?post_type=product&p=' + id, {
                    waitUntil: 'domcontentloaded',
                    timeout: 30000,
                });
                assert.equal(res.status(), 200);
                assert.equal(new URL(p.url()).origin, origin);
                assert.equal(await p.locator('#wpadminbar,body.logged-in').count(), 0);
                await p.locator('#azp-product.is-ready').waitFor();
                assert.equal(await p.locator('.azp-choice input:checked').count(), 0);
                await p
                    .locator('script[src*="azom-produktsida/assets/product.js?ver=' + version + '"]')
                    .waitFor({ state: 'attached' });
                await p.waitForLoadState('load', { timeout: 15000 }).catch(() => {});
                await p.evaluate(() =>
                    Promise.race([
                        document.fonts.ready.then(() => true),
                        new Promise((resolve) => setTimeout(resolve, 3000)),
                    ]),
                );
                await p.setViewportSize({ width: 389, height: 840 });
                const reject = p.getByRole('button', { name: /^Afvis alle$/i }).first();
                await p
                    .locator(
                        '.cky-btn-revisit-wrapper:visible,.cky-consent-container:not(.cky-hide) .cky-btn-reject:visible',
                    )
                    .first()
                    .waitFor({ state: 'visible', timeout: 4000 })
                    .catch(() => {});
                if ((await reject.isVisible()) && /Afvis alle/i.test(await reject.innerText())) {
                    await reject.click();
                    await reject.waitFor({ state: 'hidden' });
                }
                await p.waitForTimeout(380);
                await p
                    .locator('.cky-btn-revisit-wrapper')
                    .waitFor({ state: 'visible', timeout: 2000 })
                    .catch(() => {});
                assert.equal(await p.locator('.cky-consent-container:not(.cky-hide)').isVisible(), false);
                result.cookie = await p.locator('.cky-btn-revisit-wrapper').isVisible();
                if (await reject.isVisible()) {
                    await reject.tap();
                    await p.waitForTimeout(500);
                    result.cookie = await p.locator('.cky-btn-revisit-wrapper').isVisible();
                }
                const runView = async (fn, settings) => p.evaluate(fn, settings);
                // Use a fresh GET for each product. The interactions stop before the add-to-cart action.
                if (imageTest) {
                    const main = p.locator('.azp-main-img');
                    const loaded = async (optimized) => {
                        await p.waitForFunction(
                            ({ path, optimized }) => {
                                const img = document.querySelector('.azp-main-img');
                                return img.complete && img.naturalWidth > 0 && img.currentSrc.includes(path) === optimized;
                            },
                            { path: coverPath, optimized },
                        );
                    };
                    // At 390 CSS pixels and 2x, MX90 selects the 768w original. Its WebP savings
                    // are below 10%, while 600w and 800w are both smaller WebP copies.
                    const mixed = id === 3143;
                    const optimized = mode === 'images' && !mixed;
                    await loaded(optimized);
                    const mobileSource = p.locator('.azp-responsive source');
                    assert.equal(await mobileSource.count(), optimized || mixed ? 1 : 0);
                    if (mixed) {
                        assert.match(await main.evaluate((img) => img.currentSrc), /-768x768\.jpg$/);
                        const set = await mobileSource.getAttribute('srcset');
                        assert.match(set, /\.webp 600w/);
                        assert.match(set, /-768x768\.jpg 768w/);
                        assert.match(set, /\.webp 800w/);
                    }
                    result.bytes = await main.evaluate(
                        (img) => performance.getEntriesByName(img.currentSrc).at(-1)?.encodedBodySize,
                    );
                    result.tests++;
                    if (await p.locator('.azp-photo .azp-next').count()) {
                        const second = p.locator('.azp-thumbs a').nth(1);
                        await p.locator('.azp-photo .azp-next').tap();
                        await loaded(false);
                        assert.equal(await second.getAttribute('aria-current'), 'true');
                        await p.locator('.azp-zoom').tap();
                        const full = p.locator('.azp-viewer[open] .azp-plane img');
                        assert.equal(await full.getAttribute('src'), await second.evaluate((a) => a.href));
                        await p.keyboard.press('Escape');
                        await p.locator('.azp-photo .azp-prev').tap();
                        await loaded(optimized);
                        result.tests++;
                    }
                    await p.setViewportSize({ width: 1440, height: 900 });
                    await loaded(false);
                    assert.equal(await main.getAttribute('fetchpriority'), 'high');
                    result.tests++;
                }
                if (mode === 'touch') {
                    const width = [3334, 3370, 3169].includes(id) ? 320 : [7718, 3143].includes(id) ? 360 : 390;
                    const height = width === 320 ? 568 : width === 360 ? 740 : 844;
                    await p.setViewportSize({ width, height });
                    await p.waitForTimeout(330);
                    const locate = (s) => p.locator(s).first();
                    const tap = async (s) => {
                        const el = locate(s);
                        await el.tap();
                        await p.waitForTimeout(110);
                    };
                    const center = async (s) => {
                        await locate(s).evaluate((e) => e.scrollIntoView({ block: 'center', behavior: 'instant' }));
                        await p.waitForTimeout(220);
                    };
                    const expectVisible = async (s) => locate(s).waitFor({ state: 'visible' });
                    const snap = async (s) => locate(s).boundingBox();
                    const active = async (s) => locate(s).getAttribute('aria-pressed');
                    const assertFits = async (s) => {
                        const r = await snap(s);
                        assert.ok(
                            r &&
                                r.x >= -1 &&
                                r.y >= -1 &&
                                r.x + r.width <= width + 1 &&
                                r.y + r.height <= height + 1,
                            'outside viewport ' + s,
                        );
                    };
                    const choice = locate('.azp-picker');
                    const add = locate('.azp-native .single_add_to_cart_button');
                    if ([7718, 6516, 5037, 3398, 3370, 3369, 3334, 3264, 3169, 3143].includes(id))
                        assert.equal(await choice.count(), 1);
                    if (id === 9464) assert.ok(await locate('.azp-copy-body .azp-inline').count());
                    if (await locate('.azp-zoom').count()) {
                        await tap('.azp-zoom');
                        await expectVisible('.azp-viewer[open]');
                        await locate('.azp-canvas img').evaluate((img) => img.decode());
                        await assertFits('.azp-dismiss');
                        await assertFits('[data-scale="3"]');
                        const first = await snap('.azp-canvas img');
                        const galleryIndex = await locate('.azp-view-head span').textContent();
                        await tap('[data-scale="3"]');
                        assert.equal(await active('[data-scale="3"]'), 'true');
                        const zoomed = await snap('.azp-canvas img');
                        assert.ok(zoomed.width > first.width * 2.85, 'magnification');
                        await locate('.azp-canvas').focus();
                        await p.keyboard.press('ArrowRight');
                        assert.equal(await locate('.azp-view-head span').textContent(), galleryIndex);
                        await p.keyboard.press('0');
                        assert.equal(await active('[data-scale="1"]'), 'true');
                        if (await locate('.azp-filmstrip button').count()) {
                            await tap('.azp-filmstrip button:nth-child(2)');
                            assert.match(await locate('.azp-view-head span').textContent(), /^2 \//);
                            await tap('.azp-viewer [data-turn="-1"]');
                            assert.equal(await locate('.azp-view-head span').textContent(), galleryIndex);
                        }
                        await p.keyboard.press('Escape');
                        await locate('.azp-viewer').waitFor({ state: 'hidden' });
                        assert.ok(
                            await locate('.azp-zoom').evaluate((a) => document.activeElement === a),
                            'gallery focus',
                        );
                        result.tests++;
                        result.gallery = true;
                    }
                    if (await locate('.azp-filters [data-filter=camera]').count()) {
                        await center('.azp-filters');
                        await tap('.azp-filters [data-filter=camera]');
                        assert.equal(await active('[data-filter=camera]'), 'true');
                        assert.ok((await p.locator('.azp-item[data-group=camera]:visible').count()) > 0);
                        assert.equal(await p.locator('.azp-item[data-group=media]:visible').count(), 0);
                        result.tests++;
                        result.filter = true;
                        if (await locate('.azp-copy-body .azp-inline').count()) {
                            const trigger = '.azp-copy-body .azp-inline';
                            await center(trigger);
                            const before = await locate(trigger).boundingBox();
                            await tap(trigger);
                            await expectVisible('.azp-quick[open]');
                            await assertFits('.azp-quick[open] .azp-toggle-extra');
                            assert.equal(await p.locator('.azp-choice input:checked').count(), 0);
                            await tap('.azp-quick[open] .azp-toggle-extra');
                            assert.equal(await active('[data-filter=camera]'), 'true');
                            assert.equal(await p.locator('.azp-choice input:checked').count(), 1);
                            assert.equal(await locate('.azp-choice input:checked').getAttribute('value'), '3166');
                            assert.ok(
                                await locate(trigger).evaluate(
                                    (e) => e.classList.contains('is-chosen') && document.activeElement === e,
                                ),
                            );
                            await p.waitForTimeout(200);
                            const after = await locate(trigger).boundingBox();
                            result.shift = Math.round(after.y - before.y);
                            await assertFits(trigger);
                            assert.ok(Math.abs(result.shift) <= 4, 'moved after inline toggle');
                            await tap(trigger);
                            await tap('.azp-quick[open] .azp-toggle-extra');
                            assert.equal(await p.locator('.azp-choice input:checked').count(), 0);
                            assert.ok(
                                Math.abs((await snap(trigger)).y - before.y) <= 4,
                                'moved after removing extra',
                            );
                            result.inline = true;
                            result.tests++;
                        }
                        await center('.azp-filters');
                        await tap('.azp-filter-info button');
                        assert.equal(await p.locator('.azp-item[hidden]').count(), 0);
                    }
                    if (await choice.count()) {
                        await add.evaluate((e) =>
                            scrollTo({
                                top: window.scrollY + e.getBoundingClientRect().bottom + 130,
                                behavior: 'instant',
                            }),
                        );
                        await expectVisible('.azp-sticky');
                        await p.waitForTimeout(450);
                        const button = '.azp-dock-review:visible,.azp-sticky a[data-selection]:visible';
                        await assertFits(button);
                        const scrollBefore = await p.evaluate(() => scrollY);
                        await tap(button);
                        await expectVisible('.azp-picker');
                        await assertFits('.azp-sheet-head .azp-sheet-close:visible');
                        const target = '.azp-picker button:last-child';
                        const value = await locate(target).getAttribute('data-value');
                        await tap(target);
                        await p.waitForFunction(() => !document.querySelector('.azp-review-action').disabled);
                        assert.equal(await active(target), 'true');
                        await assertFits('.azp-review-action');
                        const original = await p.evaluate(
                            () =>
                                document.querySelector(
                                    '.azp-native select.wapf-input,.azp-native .wapf-input:checked,.variations-2 input:checked',
                                )?.value,
                        );
                        assert.equal(original, value);
                        await tap('#azp-selection .azp-sheet-close');
                        await expectVisible('.azp-dock-review');
                        assert.ok(
                            Math.abs((await p.evaluate(() => scrollY)) - scrollBefore) < 90,
                            'moved after selecting option',
                        );
                        await assertFits('.azp-dock-buy');
                        assert.ok((await snap('.azp-dock-buy')).width > 86);
                        result.tests++;
                        result.picker = true;
                    }
                    if (id === 6717) assert.equal(await p.locator('.azp-dock-buy,.azp-choice').count(), 0);
                }
                if (mode === 'layout') {
                    for (const [width, height] of sizes) {
                        await p.setViewportSize({ width, height });
                        const report = await runView(
                            async ({ id, width, height }) => {
                                const q = (s) => document.querySelector(s),
                                    all = (s) => [...document.querySelectorAll(s)];
                                const box = (e) => {
                                    if (!e) return;
                                    let r = e.getBoundingClientRect();
                                    return [r.left, r.top, r.width, r.height].map(Math.round);
                                };
                                const tick = () =>
                                    new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
                                const visible = (e) => e && e.offsetWidth && e.offsetHeight;
                                const fails = [],
                                    bad = (what, detail) => fails.push([width, what, detail]);
                                const root = q('#azp-product'),
                                    dock = q('.azp-sticky'),
                                    add = q('.azp-native .single_add_to_cart_button');
                                window.scrollTo({ top: 0, behavior: 'instant' });
                                await tick();
                                const actual = document.documentElement.clientWidth;
                                const stock = id !== 6717;
                                if (width !== innerWidth) bad('viewport', innerWidth);
                                if (!stock && (visible(add) || visible(dock) || q('.azp-choice'))) bad('stock', id);
                                if (document.documentElement.scrollWidth > actual + 2)
                                    bad('page', document.documentElement.scrollWidth - actual);
                                if (root.scrollWidth > root.clientWidth + 1)
                                    bad('root', root.scrollWidth - root.clientWidth);
                                if (all('.azp-choice input:checked').length) bad('preselection', 1);
                                if (
                                    q('#azp-reviews') &&
                                    q('#azp-extras') &&
                                    q('#azp-extras').getBoundingClientRect().top >=
                                        q('#azp-reviews').getBoundingClientRect().top
                                )
                                    bad('order', 1);
                                if (q('.azp-filters') && all('.azp-item[hidden]').length) bad('hidden', 1);
                                for (const [name, target] of [
                                    ['add', add],
                                    ['filter', q('.azp-filters button')],
                                    ['option', q('.azp-field-options button')],
                                    ['choice', q('.azp-choice')],
                                    ['zoom', q('.azp-zoom')],
                                ]) {
                                    if (!visible(target)) continue;
                                    const r = box(target);
                                    if (
                                        r[0] < -2 ||
                                        r[0] + r[2] > actual + 2 ||
                                        r[2] < 43 ||
                                        r[3] < 43 ||
                                        target.scrollWidth > target.clientWidth + 3
                                    )
                                        bad(name, [...r, actual, target.scrollWidth - target.clientWidth]);
                                }
                                const description = q('#azp-description');
                                const summary = q('#azp-reviews .Wsrspfapp-row-stars');
                                if (width >= 768 && visible(summary) && summary.scrollWidth > summary.clientWidth + 2)
                                    bad('review summary width', [box(summary), summary.scrollWidth]);
                                const models = q('.azp-copy-body > .azp-models + :is(ul,ol)');
                                if (models && models.childElementCount >= 6 && !models.querySelector('[hidden]')) {
                                    const split = getComputedStyle(models).columnCount === '2';
                                    if (split !== (width > 900 && description.hasAttribute('data-columns')))
                                        bad('model list columns', [width, split]);
                                }
                                if (width > 900 && description) {
                                    const overview = q('#azp-description > .azp-overview');
                                    const copy = q('#azp-description > .azp-copy-body');
                                    const intro = q('#azp-description > .azdk-product-intro');
                                    if (!overview || !copy) {
                                        bad('description missing', id);
                                    } else {
                                        const area = description.getBoundingClientRect();
                                        const body = copy.getBoundingClientRect();
                                        if (body.width < Math.min(area.width * 0.8, 960) || copy.scrollWidth > copy.clientWidth + 2)
                                            bad('description width', [box(copy), box(description)]);
                                        if (intro && intro.getBoundingClientRect().bottom > body.top + 1)
                                            bad('intro overlaps copy', [box(intro), box(copy)]);
                                        // The shop header can resize the whole page. Measure inside this section.
                                        const start = overview.getBoundingClientRect().top - area.top;
                                        scrollTo({ top: scrollY + body.top + Math.min(280, body.height / 3), behavior: 'instant' });
                                        await tick();
                                        const menu = overview.getBoundingClientRect();
                                        if (
                                            getComputedStyle(overview).position !== 'static' ||
                                            Math.abs(menu.top - description.getBoundingClientRect().top - start) > 2 ||
                                            menu.bottom > (intro || copy).getBoundingClientRect().top + 1
                                        )
                                            bad('description overlap on scroll', [box(overview), box(copy)]);
                                    }
                                }
                                let dockVisible = false;
                                if (width <= 900 && add && stock && dock) {
                                    scrollTo({
                                        top: scrollY + add.getBoundingClientRect().bottom + 130,
                                        behavior: 'instant',
                                    });
                                    await tick();
                                    await tick();
                                    if (visible(dock)) {
                                        dockVisible = true;
                                        const btn =
                                            q('.azp-sticky .azp-dock-buy:not([hidden])') ||
                                            q('.azp-sticky a[data-selection]:not([hidden])');
                                        const r = box(dock),
                                            b = box(btn),
                                            dot = box(q('.cky-btn-revisit-wrapper'));
                                        if (
                                            !b ||
                                            b[2] < 86 ||
                                            b[3] < 43 ||
                                            b[3] > 71 ||
                                            b[0] + b[2] > actual + 1 ||
                                            b[0] < 0 ||
                                            r[3] > 104 ||
                                            r[1] + r[3] > height ||
                                            dock.scrollWidth > dock.clientWidth + 2
                                        )
                                            bad('dock', [r, b, actual, btn?.innerText]);
                                        if (dot && dot[0] + dot[2] > r[0] + 1 && dot[1] < r[1] + r[3])
                                            bad('cookie', [dot, r]);
                                        if (b) {
                                            const hit = document.elementFromPoint(b[0] + b[2] / 2, b[1] + b[3] / 2);
                                            if (!hit || !btn.contains(hit))
                                                bad('occluded', hit?.className?.toString()?.slice(0, 40));
                                        }
                                    }
                                }
                                if (width <= 900 && dock && stock) {
                                    scrollTo({
                                        top:
                                            window.scrollY + root.getBoundingClientRect().bottom - innerHeight + 60,
                                        behavior: 'instant',
                                    });
                                    await tick();
                                    await tick();
                                    if (root.getBoundingClientRect().bottom < innerHeight - 4 && visible(dock))
                                        bad('related', box(dock));
                                }
                                return { fails, dockVisible };
                            },
                            { id, width, height },
                        );
                        result.tests++;
                        if (report.dockVisible) result.docks++;
                        errors.push(...report.fails);
                    }
                }
                if (id !== 6717 && mode === 'layout' && result.docks === 0) errors.push(['dock', 'not tested']);
            } catch (err) {
                errors.push(['exception', err.name, String(err.message).split('\n')[0].slice(0, 135)]);
            } finally {
                await p.close();
            }
            results.push(result);
            console.log(JSON.stringify(result));
        }
    } finally {
        await browser.close();
    }
    process.exitCode = results.some((r) => r.errors.length) ? 1 : 0;
};
run().catch((e) => {
    console.error(e.message.slice(0, 140));
    process.exitCode = 2;
});
