/* AZOM DK. The catalogue, checks and progress stay in the browser. */
(() => {
    'use strict';
    const root = document.getElementById('azig');
    if (!root || root.classList.contains('ag-ready')) return;
    const one = (selector, scope = root) => scope.querySelector(selector);
    const all = (selector, scope = root) => Array.from(scope.querySelectorAll(selector));
    const { biler: cars, produkter: products, kilder: sources, tilbehor: guides = {}, recent = [] } = JSON.parse(one('#azig-data').textContent);
    if (!cars || !products || !sources) return;

    const input = one('#azig-search');
    const finder = one('.ag-finder');
    const list = one('#azig-list');
    const popup = one('.ag-popup');
    const empty = one('.ag-empty');
    const clear = one('.ag-clear');
    const model = one('#azig-model');
    const picture = one('#azig-picture');
    const preview = one('.ag-preview');
    const devices = all('[data-device]');
    const plans = all('[data-plan]');
    const params = new URLSearchParams(location.search);
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)');
    const desktop = window.matchMedia('(min-width: 901px)');
    const header = document.querySelector('.nav02.w-nav');
    const sizeHeader = () => {
        const fixed = header && getComputedStyle(header).position === 'fixed';
        const edge = fixed ? Math.ceil(header.getBoundingClientRect().bottom) : 0;
        const occupied = Math.max(0, Math.round(root.getBoundingClientRect().top + window.scrollY));
        root.style.setProperty('--navedge', Math.max(0, edge) + 'px');
        root.style.setProperty('--inset', Math.max(0, edge - occupied) + 'px');
    };
    sizeHeader();
    if (header && 'ResizeObserver' in window) new ResizeObserver(sizeHeader).observe(header);
    window.addEventListener('resize', sizeHeader, { passive: true });
    const state = { car: '', product: '', device: 'radio', confirmed: false, unavailable: false };
    const useMemory = root.dataset.memory !== '0';
    const profile = () => cars[state.car] || products[state.product]?.guide;
    const plan = () => plans.find(el => el.dataset.plan === state.device);
    const device = () => devices.find(el => el.dataset.device === state.device);
    const has = (map, key) => Boolean(key && Object.prototype.hasOwnProperty.call(map, key));
    const el = (tag, text, cls = '') => {
        const node = document.createElement(tag);
        node.textContent = text;
        if (cls) node.className = cls;
        return node;
    };
    const zoom = one('#azig-zoom');
    function resizePicture(enlarge) {
        preview.classList.toggle('ag-magnified', enlarge);
        zoom.setAttribute('aria-pressed', String(enlarge));
        one('span', zoom).textContent = enlarge ? 'Vis hele billedet' : 'Zoom ind';
        preview.scrollTop = 0;
        preview.scrollLeft = enlarge ? (preview.scrollWidth - preview.clientWidth) / 2 : 0;
    }
    zoom.addEventListener('click', () => resizePicture(!preview.classList.contains('ag-magnified')));
    preview.addEventListener('click', event => {
        if (event.target.matches('img')) resizePicture(!preview.classList.contains('ag-magnified'));
    });
    // Keep an ordinary image link as the no-JavaScript and older browser fallback.
    function offerPicture(link, thumbnail = false) {
        const path = link.getAttribute('href');
        if ((!link.dataset.picture && !path?.startsWith('/wp-content/uploads/')) || !picture?.showModal) return;
        link.setAttribute('aria-haspopup', 'dialog');
        if (thumbnail) {
            const thumb = new Image(86, 62);
            thumb.alt = '';
            thumb.loading = 'lazy';
            thumb.src = path;
            thumb.addEventListener('error', () => thumb.remove());
            link.prepend(thumb);
        }
        link.addEventListener('click', event => {
            if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
            event.preventDefault();
            const title = link.dataset.picture || one('strong', link).textContent;
            const full = new Image();
            full.alt = title;
            full.src = link.href;
            full.addEventListener('error', () => full.replaceWith(el('p', 'Billedet kunne ikke indlæses. Prøv at åbne det i fuld størrelse.')));
            preview.replaceChildren(full);
            one('#azig-caption').textContent = title;
            one('a', picture).href = link.href;
            picture.showModal();
            resizePicture(false);
        });
    }
    all('.ag-links a, a[data-picture]').forEach(link => offerPicture(link));
    one('button', picture).addEventListener('click', () => picture.close());
    picture.addEventListener('click', event => {
        if (event.target !== picture) return;
        const rect = picture.getBoundingClientRect();
        if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) picture.close();
    });
    picture.addEventListener('close', () => preview.replaceChildren());
    const jump = target => {
        target.focus({ preventScroll: true });
        target.scrollIntoView({ behavior: reduced.matches ? 'instant' : 'smooth', block: 'start' });
    };

    // Keep SKUs separate from names so suffixes can't match years or screen sizes.
    const skuKey = value => String(value).trim().toLowerCase().replace(/\s*[-‐‑‒–—−]\s*/g, '-');
    const roman = { iv: 4, v: 5, vi: 6, vii: 7, viii: 8 };
    const normalize = value => String(value).normalize('NFD').replace(/\p{M}/gu, '')
        .toLowerCase().replace(/ø/g, 'o').replace(/æ/g, 'ae')
        .replace(/\bvolkswagen\b/g, 'vw').replace(/\bserie(s)?\b/g, 'serie')
        .replace(/[^a-z0-9]+/g, ' ').trim()
        .replace(/\bgolf *(?:mk *)?(iv|viii?|vi?|[0-9]{1,2})\b/g, (_, n) => 'golf ' + (roman[n] || n));
    const compact = str => str.replaceAll(' ', '');
    const searchable = hit => ({
        ...hit, normalized: normalize(hit.title), joined: compact(hit.terms), tokens: new Set(hit.terms.split(' ')),
    });
    const carIndex = Object.entries(cars).map(([id, car]) => ({
        id, title: car.title, category: 'car',
        caption: car.type === 'hold' ? 'Kontakt AZOM før montering' : 'Se tjekpunkter til bilen',
        terms: normalize(car.title + ' ' + car.terms),
    })).map(searchable);
    const itemIndex = Object.entries(products).map(([id, item]) => ({
        id, title: [item.name, item.variant].filter(Boolean).join(' · '), category: 'product',
        caption: item.sku ? 'Varenr. ' + item.sku : item.guide?.template ? 'Se vejledning' : 'AZOM · ' + item.name,
        terms: normalize([item.name, item.variant].join(' ')), sku: skuKey(item.sku || ''),
    })).map(searchable);
    const related = id => carIndex.filter(hit => cars[hit.id].products.includes(Number(id)));
    const subjects = all('.ag-topic');
    const subjectTitle = row => one('summary > span', row).textContent;
    const topics = [
        ['stik', 'Stik og tilbehør', 'iso quadlock adapter kabel canbus can bus gps fakra dab radioantenne bakkamera'],
        ['telefon', 'CarPlay og Android Auto', 'telefon iphone bluetooth androidauto apple usb wifi'],
        ...all('#fejlfinding details').map(row => [row.id, one('summary', row).textContent, 'fejl problem']),
        ['downloads', 'Manualer og downloads', 'pdf tjekliste print manual vejledning plus android xbo standard 2 0'],
        ...subjects.map(row => [row.id, subjectTitle(row), row.dataset.terms]),
    ].map(([id, title, words]) => ({
        id, title, category: 'topic', caption: 'Gå til afsnit', terms: normalize(title + ' ' + words),
    }));
    const index = [...carIndex, ...itemIndex, ...topics.map(searchable)];
    // A precise task should outrank an overview that also mentions the part.
    // Exact SKU matches still take precedence over every topic.
    const taskAliases = new Map([
        ['iso', 'iso'], ['quadlock', 'iso'], ['can', 'can'], ['canbus', 'can'], ['canbox', 'can'],
        ['ratknapper', 'rat'], ['ratbetjening', 'rat'], ['ratstyring', 'rat'],
        ['bakkamera', 'bakkamera'], ['backkamera', 'bakkamera'], ['frontkamera', 'frontkamera'],
        ['reverse', 'bakkamera'], ['nosignal', 'signal'], ['deltbillede', 'signal'], ['360', 'kamera-360'],
        ['dab', 'dab'], ['dabz', 'dab'], ['rds', 'fm'], ['rca', 'rca'], ['mikrofon', 'mikrofon'],
        ['carplay', 'mobil'], ['androidauto', 'mobil'], ['applecarplay', 'mobil'],
        ['zlink', 'mobil'], ['tlink5', 'mobil'], ['carlink', 'mobil'], ['carlink20', 'mobil'],
        ['mic', 'mikrofon'], ['backmic', 'mikrofon'], ['micswitch', 'mikrofon'],
        ['micgain', 'mic-niveau'], ['lavmikrofon', 'mic-niveau'], ['lavlyd', 'lyd'],
        ['pin', 'pin'], ['pinkode', 'pin'], ['pinkoder', 'pin'], ['factorysettings', 'pin'],
        ['igo', 'igo'], ['obd', 'obd'], ['obd2', 'obd'], ['tpms', 'tpms'],
    ]);

    function results(value, itemsOnly = false) {
        const raw = value.trim().replace(/^(?:azom|vare ?nr\.?|varenummer|sku)(?:\s*[:#]\s*|\s+)/i, '');
        const q = normalize(raw);
        if (!q) return value.trim() ? [] : itemsOnly ? itemIndex :
            carIndex.filter(x => ['golf-5-6', 'volvo-v70', 'ducato', 'bmw-f', 'toyota-auris'].includes(x.id));
        const key = skuKey(raw);
        const sku = itemIndex.filter(hit => hit.sku === key);
        if (sku.length) return sku;
        if (/^\d{5,}(?:-\d*)*$/.test(key)) {
            const partial = itemIndex.filter(hit => hit.sku.startsWith(key));
            if (partial.length || root.classList.contains('ag-wait') || itemsOnly) return partial;
            return index.filter(hit => hit.id === 'guide-pin' && hit.tokens.has(key));
        }
        const electric = /\b(?:el? ?golf|golf (?:el|elbil))\b/.test(q);
        if (electric && !itemsOnly) return carIndex.filter(hit => hit.id === 'e-golf');
        const preferred = taskAliases.get(compact(q));
        const golf = !electric && q.match(/\bgolf (\d{1,2})\b/);
        const series = /\bbmw\b/.test(q) && q.match(/\b(\d) serie\b/);
        const terms = q.split(' ');
        const years = terms.filter(word => /^(?:19|20)\d{2}$/.test(word));
        const words = terms.filter(word => !years.includes(word));
        const scored = [];
        for (const hit of itemsOnly ? itemIndex : index) {
            if (hit.category === 'topic' && root.classList.contains('ag-wait')) continue;
            const title = hit.normalized;
            if (hit.category === 'topic' && preferred && hit.id === 'guide-' + preferred) {
                scored.push([100, hit]);
                continue;
            }
            if (/\bgolf 7 5\b/.test(q) && hit.id === 'golf-7') continue;
            if (golf && (hit.id === 'e-golf' || !(' ' + hit.terms + ' ').includes(' golf ' + golf[1] + ' '))) continue;
            if (series && !hit.terms.includes(series[1] + ' serie')) continue;
            if (!words.length || !words.every(word => /^\d+$/.test(word) ? hit.tokens.has(word) :
                hit.terms.includes(word) || hit.joined.includes(word))) continue;
            let score = hit.category === 'car' ? 8 : 0;
            if (title === q || compact(title) === compact(q)) score += 60;
            if (title.startsWith(q)) score += 20;
            if (title.includes(q)) score += 10;
            score += words.filter(w => title.split(' ').includes(w)).length * 5;
            if (years.some(year => [...hit.terms.matchAll(/\b((?:19|20)\d\d) ((?:19|20)\d\d)\b/g)]
                .some(([, start, end]) => year >= start && year <= end))) score += 12;
            scored.push([score, hit]);
        }
        // Years only affect ranking. Neither the catalogue nor this search guarantees fit.
        return scored.sort((a, b) => b[0] - a[0]).map(pair => pair[1]);
    }

    let hits = [];
    let cursor = -1;
    function setCursor(next) {
        if (cursor >= 0 && list.children[cursor]) list.children[cursor].setAttribute('aria-selected', 'false');
        cursor = next;
        const option = list.children[cursor];
        if (!option) {
            input.removeAttribute('aria-activedescendant');
            return;
        }
        option.setAttribute('aria-selected', 'true');
        input.setAttribute('aria-activedescendant', option.id);
        option.scrollIntoView({ block: 'nearest' });
    }
    function close() {
        setCursor(-1);
        input.setAttribute('aria-expanded', 'false');
        popup.hidden = true;
        one('#azig-count').textContent = '';
    }
    function suggest() {
        setCursor(-1);
        hits = results(input.value);
        clear.hidden = !input.value;
        const options = hits.map((hit, i) => {
            const item = el('div', '');
            item.setAttribute('role', 'option');
            item.id = 'azig-result-' + i;
            item.setAttribute('aria-selected', 'false');
            item.append(el('strong', hit.title), el('small', hit.caption));
            item.addEventListener('click', () => select(hit));
            return item;
        });
        list.replaceChildren(...options);
        empty.hidden = hits.length > 0;
        input.setAttribute('aria-expanded', 'true');
        popup.hidden = false;
        popup.scrollTop = 0;
        one('#azig-count').textContent = hits.length ? hits.length + ' forslag. Vælg med pil op og ned.' : 'Ingen forslag. Prøv en anden model.';
    }
    function select(hit) {
        if (!hit) return;
        close();
        if (hit.category === 'topic') {
            const section = document.getElementById(hit.id);
            if (section.matches('.ag-topic')) return openSubject(section, true);
            if (section.matches('details')) section.open = true;
            section.setAttribute('tabindex', '-1');
            jump(section);
            return;
        }
        input.value = hit.title;
        clear.hidden = false;
        if (hit.category === 'car') {
            choose(hit.id, '');
        } else {
            const choices = related(hit.id);
            choose(choices.length === 1 ? choices[0].id : '', hit.id);
        }
        jump(model);
    }
    function submit() {
        if (cursor >= 0) return select(hits[cursor]);
        if (popup.hidden) suggest();
        if (hits.length === 1) return select(hits[0]);
        input.focus({ preventScroll: true });
        if (hits.length) setCursor(0);
    }
    one('.ag-go').addEventListener('click', submit);
    input.addEventListener('input', suggest);
    input.addEventListener('click', () => { if (popup.hidden) suggest(); });
    input.addEventListener('keydown', event => {
        if (event.isComposing) return;
        if (event.key === 'Escape') {
            event.preventDefault();
            close();
        } else if (['ArrowDown', 'ArrowUp'].includes(event.key)) {
            event.preventDefault();
            if (popup.hidden) suggest();
            if (hits.length) setCursor(event.key === 'ArrowDown' ? (cursor + 1) % hits.length : cursor <= 0 ? hits.length - 1 : cursor - 1);
        } else if (event.key === 'Enter') {
            event.preventDefault();
            submit();
        }
    });
    clear.addEventListener('click', () => {
        input.value = '';
        input.focus({ preventScroll: true });
        suggest();
    });
    all('[data-search]').forEach(btn => btn.addEventListener('click', () => {
        input.value = btn.dataset.search;
        suggest();
        const matches = hits.filter(hit => hit.category === 'car');
        if (matches.length === 1) select(matches[0]);
        else input.focus({ preventScroll: true });
    }));
    document.addEventListener('pointerdown', event => { if (!finder.contains(event.target)) close(); });
    document.addEventListener('focusin', event => { if (!finder.contains(event.target)) close(); });
    finder.addEventListener('keydown', event => {
        if (event.key === 'Escape') {
            close();
            input.focus({ preventScroll: true });
        }
    });

    function guideURL(share = false) {
        const url = new URL(location.href);
        if (share) url.search = '';
        for (const key of [...url.searchParams.keys()]) {
            if (/^(?:bil|vare|type)\[/.test(key)) url.searchParams.delete(key);
        }
        Object.entries({ bil: state.car, vare: state.product, type: state.device }).forEach(([key, value]) => {
            if (value && !(key === 'type' && (value === 'radio' && !profile() || value === profile()?.type))) {
                url.searchParams.set(key, value);
            } else url.searchParams.delete(key);
        });
        if (share) url.hash = 'montering';
        return url;
    }

    function showCar() {
        const car = profile();
        const product = products[state.product];
        const choices = one('#azig-choices');
        const references = one('#azig-references');
        const item = one('#azig-product');
        const waiting = product && !car;
        const hold = state.device === 'hold';
        const checkSystem = product?.mmi && !state.confirmed && !hold;
        const blocked = Boolean(waiting || hold || checkSystem);
        model.hidden = !car && !product && !state.unavailable;
        root.classList.toggle('ag-wait', blocked);
        one('.ag-columns').hidden = blocked;
        one('.ag-empty a[href="#enheder"]').hidden = blocked;
        one('#azig-reset').hidden = blocked;
        model.classList.toggle('ag-hold', hold || checkSystem);
        if (model.hidden) return;
        one('#azig-model-label').textContent = product ? 'Din vare' : 'Din vejledning';
        one('#azig-model-name').textContent = state.unavailable ? 'Vejledningen er ikke længere tilgængelig' :
            car ? car.title : [product.name, product.variant].filter(Boolean).join(' · ');
        const manual = one('#azig-manual');
        manual.hidden = blocked || !product?.manual;
        if (manual.hidden) manual.removeAttribute('href');
        else manual.setAttribute('href', product.manual);
        item.hidden = !product;
        if (product) {
            const productLink = el('a', 'Se produktet');
            productLink.href = product.path;
            const label = car?.title === product.name ? '' : product.name;
            const meta = [label, product.sku ? 'Varenr. ' + product.sku : ''].filter(Boolean).join(' · ');
            item.replaceChildren(meta ? meta + '  ·  ' : '', productLink);
        }
        one('#azig-guidance').hidden = !car;
        choices.hidden = !waiting && !checkSystem;
        one('#azig-stop').hidden = !hold && !checkSystem;
        if (state.unavailable) {
            choices.hidden = false;
            choices.replaceChildren(el('p', 'Søg efter din vare igen, eller kontakt AZOM med model og varenummer. Vent med at montere, til du har den rigtige vejledning.'));
            return;
        }
        if (waiting) {
            choices.replaceChildren(el('h3', 'Hvilken bil har du?'),
                el('p', 'Vælg din bil for at få de rigtige tjekpunkter. Listen er ikke en garanti for, at radioen passer.'));
            related(state.product).forEach(hit => {
                const button = el('button', hit.title);
                button.type = 'button';
                button.addEventListener('click', () => {
                    choose(hit.id, state.product);
                    jump(model);
                });
                choices.append(button);
            });
            return;
        }
        if (checkSystem) {
            const confirm = el('button', 'Min Audi har ikke MMI');
            confirm.type = 'button';
            confirm.addEventListener('click', () => {
                state.confirmed = true;
                showCar();
                jump(model);
            });
            choices.replaceChildren(el('h3', 'Har din Audi MMI?'),
                el('p', 'Denne RFX 8,8″ passer ikke til MMI. Har bilen MMI, eller er du i tvivl, så lad originalen sidde og kontakt AZOM.'), confirm);
            one('#azig-guidance').hidden = true;
            return;
        }
        one('#azig-before').textContent = hold ? 'Vent med monteringen' : 'Tjek før du begynder';
        const checks = [...car.checks];
        if (product?.mmi && !hold) checks[0] = 'Denne RFX 8,8″ er kun til biler uden MMI.';
        if (product?.help && !hold) checks.push('Produktet har varianter, der skal afklares med AZOM. Tjek betingelserne under “Se produktet”, før du begynder.');
        if (product?.tip && !hold) checks.push(product.tip);
        one('#azig-checks').replaceChildren(...checks.map(line => el('li', line)));
        references.replaceChildren(...car.refs.map(key => {
            const [label, caption, href] = sources[key];
            const anchor = el('a', '');
            anchor.append(el('strong', label), el('small', caption));
            anchor.href = href;
            offerPicture(anchor, true);
            return anchor;
        }));
        references.hidden = !car.refs.length;
        one('#azig-scope').textContent = hold || car.template ? '' : car.refs.length ?
            'Sammenlign billederne med din bil. Eksterne diagrammer gælder det viste sæt. Brug altid AZOMs eget diagram til ledningerne.' :
            'Tjek at enhedstypen nedenfor svarer til dit sæt. Årgang og bilmodel alene kan ikke bekræfte pasformen.';
    }

    function updateProgress() {
        const active = plan();
        if (!active) return;
        const boxes = all('input[type=checkbox]', active);
        const count = boxes.filter(box => box.checked).length;
        boxes.forEach(box => box.closest('details').classList.toggle('ag-complete', box.checked));
        const meter = one('progress');
        meter.max = boxes.length;
        meter.value = count;
        one('#azig-done').textContent = count + ' af ' + boxes.length + ' trin';
        one('#azig-restart').hidden = !count;
        one('#azig-memory').textContent = count === boxes.length ? 'Alle trin er markeret. Kontrollér bilen før kørsel.' :
            count ? (useMemory ? 'Dine krydser gemmes i denne fane.' : 'Krydserne gemmes kun, mens siden er åben.') : '';
    }

    const memoryKey = () => ['azom-dk-guide-v1', state.car, state.product, profile()?.template || state.device].join('.');
    function remember() {
        updateProgress();
        if (!useMemory) return;
        try {
            const record = all('input[type=checkbox]', plan()).map(box => box.checked);
            if (record.some(Boolean)) sessionStorage.setItem(memoryKey(), JSON.stringify(record));
            else sessionStorage.removeItem(memoryKey());
        } catch { one('#azig-memory').textContent = 'Krydserne gemmes kun, mens siden er åben.'; }
    }

    function accessorySteps(key) {
        const [title, , ...steps] = guides[key];
        const target = one('#azig-accessory');
        const radioSteps = all('[data-plan="radio"] .ag-step');
        const last = radioSteps[radioSteps.length - 1];
        target.replaceChildren(...steps.map(([task, text], i) => {
            const step = (i === steps.length - 1 ? last : radioSteps[i]).cloneNode(true);
            step.classList.remove('ag-complete');
            one('summary > span:nth-child(2)', step).textContent = task;
            one('.ag-num span', step).textContent = i + 1;
            one('ul', step).replaceChildren(el('li', text));
            one('label span', step).textContent = 'Trin ' + (i + 1) + ' udført';
            one('.ag-caution', step)?.remove();
            setupStep(step);
            return step;
        }));
        return title;
    }

    function choose(car, product, type = '', initial = false, missing = false) {
        state.unavailable = missing;
        if (state.product !== product || state.car !== car) state.confirmed = false;
        state.car = car;
        state.product = product;
        const mode = profile()?.type;
        state.device = missing ? 'hold' : mode || type || 'radio';
        const accessory = state.device === 'accessory';
        const title = accessory ? accessorySteps(profile().template) : '';
        one('.ag-accessory-side').hidden = !accessory;
        one('.ag-device:not(.ag-accessory-side)').hidden = accessory;
        showCar();
        suggestSubjects();
        devices.forEach(btn => btn.setAttribute('aria-pressed', String(btn === device())));
        plans.forEach(p => { p.hidden = p !== plan(); });
        one('#azig-feedback').textContent = '';
        one('#azig-note').hidden = true;
        one('#azig-copy-status').textContent = '';
        if (plan()) {
            let saved = [];
            try {
                const record = useMemory && JSON.parse(sessionStorage.getItem(memoryKey()));
                if (Array.isArray(record)) saved = record;
            } catch { /* Optional, per-tab memory. */ }
            const steps = all('.ag-step', plan());
            const next = steps.findIndex((_, i) => saved[i] !== true);
            steps.forEach((step, i) => {
                step.open = i === Math.max(0, next);
                one('input', step).checked = saved[i] === true;
            });
            one('#azig-plan-title').textContent = title || (state.device === 'radio' ? 'Montering trin for trin' : one('strong', device()).textContent + ' trin for trin');
            updateProgress();
        }
        if (!initial) {
            const url = guideURL();
            url.hash = '';
            try { history.replaceState(history.state, '', url); } catch { /* Local previews may not have history access. */ }
        }
        // Expose the validated selection, including a sole matching vehicle on a product link.
        root.dataset.car = state.car;
        root.dataset.product = state.product;
        root.dispatchEvent(new Event('azig:choice'));
    }
    devices.forEach(btn => btn.addEventListener('click', () => {
        const type = btn.dataset.device;
        if (type !== state.device) {
            // A different device is a fresh, generic plan without the previous car's checks.
            choose('', '', type);
            input.value = '';
            clear.hidden = true;
        }
        if (!desktop.matches) jump(one('#azig-plan-title'));
    }));
    all('#azig-change, #azig-other').forEach(button => button.addEventListener('click', () => {
        jump(input);
        input.select();
        suggest();
    }));
    one('#azig-reset').addEventListener('click', () => {
        input.value = '';
        clear.hidden = true;
        choose('', '');
        jump(one('#azig-plan-title'));
    });
    one('#azig-restart').addEventListener('click', () => {
        all('input', plan()).forEach(box => { box.checked = false; });
        remember();
        choose(state.car, state.product, state.device);
        jump(one('#azig-plan-title'));
    });
    function setupStep(step) {
        one('input', step).addEventListener('change', remember);
        one('.ag-next', step)?.addEventListener('click', () => {
            const next = step.nextElementSibling;
            next.open = true;
            step.open = false;
            jump(one('summary', next));
        });
    }
    all('.ag-step').forEach(setupStep);

    // Print every step of the chosen procedure, including the collapsed ones.
    let closed = [];
    window.addEventListener('beforeprint', () => {
        closed = all('.ag-plan:not([hidden]) details:not([open])');
        closed.forEach(step => { step.open = true; });
    });
    window.addEventListener('afterprint', () => {
        closed.forEach(step => { step.open = false; });
        closed = [];
    });
    all('.ag-print').forEach(button => button.addEventListener('click', () => window.print()));
    async function copyLink(url, feedback) {
        try {
            await navigator.clipboard.writeText(url);
            feedback.textContent = 'Linket er kopieret.';
        } catch {
            const field = el('input', '');
            field.setAttribute('aria-label', 'Link til guide');
            field.readOnly = true;
            field.value = url;
            feedback.replaceChildren(field);
            field.select();
        }
    }
    one('.ag-share').addEventListener('click', () => {
        copyLink(guideURL(true).href, one('#azig-feedback'));
    });
    one('.ag-copy-help').addEventListener('click', async () => {
        const product = products[state.product];
        const text = [
            'Bil og årgang: ' + (cars[state.car]?.title || '…'),
            'AZOM-model og varenr.: ' + (product ? product.name + ' ' + product.sku : '…'),
            'Originalradio og lydsystem: …', 'Hvad sker der, og på hvilket trin? …',
            'Det har jeg allerede prøvet: …', 'Billeder af front og synlige stik uden personoplysninger.',
        ].join('\n');
        const note = one('#azig-note');
        try {
            await navigator.clipboard.writeText(text);
            one('#azig-copy-status').textContent = ' Kopieret. Udfyld felterne, før du kontakter os.';
        } catch {
            note.value = text;
            note.hidden = false;
            note.select();
        }
    });

    // The marker follows the chosen drawing. Never reuse connector letters across models.
    const panels = all('[data-layout]');
    const ports = all('[data-port]');
    const diagram = one('.ag-enlarge');
    const sheet = one('.ag-diagram-sheet');
    let panel = panels[0];
    let port = ports[0];
    function markPort() {
        const markers = JSON.parse(panel.dataset.markers);
        const [label, x, y] = markers[Number(port.dataset.port)];
        const marker = one('.ag-marker', sheet);
        marker.style.left = x + '%';
        marker.style.top = y + '%';
        ports.forEach((button, i) => {
            button.setAttribute('aria-pressed', String(button === port));
            one('small', button).textContent = markers[i][0];
        });
        const note = one('.ag-port-info');
        one('h3', note).textContent = one('span', port).textContent + ' · ' + label;
        one('p', note).textContent = port.dataset.hint;
        one('a', note).href = '#guide-' + port.dataset.guide;
    }
    function setPanel(next) {
        panel = next;
        panels.forEach(button => button.setAttribute('aria-pressed', String(button === panel)));
        const { image, width, height } = panel.dataset;
        const title = one('span', panel).textContent;
        const img = one('img', sheet);
        diagram.dataset.picture = title;
        diagram.href = image;
        img.alt = 'Radioens bagside · ' + title;
        img.width = Number(width);
        img.height = Number(height);
        sheet.style.maxWidth = (440 * Number(width) / Number(height)) + 'px';
        sheet.style.setProperty('--ag-ratio', Number(width) / Number(height));
        sheet.style.aspectRatio = width + ' / ' + height;
        img.src = image;
        markPort();
    }
    if (panels.length) {
        panels.forEach(button => button.addEventListener('click', () => setPanel(button)));
        ports.forEach(button => button.addEventListener('click', () => {
            port = button;
            markPort();
        }));
        setPanel(panel);
    }

    // Context links refer to the same articles as search, printing and share links.
    const recommendations = {
        camera: ['bakkamera', 'traadloest', 'signal'], 'cam-adapt': ['originalkamera', 'signal'],
        dashcam: ['frontkamera', 'medier'], dab: ['dab', 'wifi'], phone: ['mobil', 'wifi'],
        antenna: ['fm', 'wifi'], steering: ['rat', 'can'], harness: ['iso', 'batteri', 'can'],
        amplifier: ['lyd', 'rca'], dsp: ['lyd', 'rca'], video: ['rca', 'medier'],
        mic: ['mikrofon', 'mic-niveau'], obd: ['obd'], pressure: ['tpms'],
        dax3: ['mobil', 'frontkamera'], xp90: ['frontkamera', 'signal'],
        radio: ['iso', 'can', 'bakkamera'], skaerm: ['lyd', 'mobil', 'wifi'],
        ducato: ['xbo', 'xbo-ramme', 'can-bil', 'xbo-tur'],
    };
    function suggestSubjects() {
        const box = one('#azig-related');
        if (root.dataset.related === '0') { box.hidden = true; return; }
        const template = profile()?.template;
        const keys = state.car === 'ducato' && !template ? recommendations.ducato :
            recommendations[template || state.device] || [];
        const anchors = keys.map(key => document.getElementById('guide-' + key)).filter(Boolean).map(row => {
            const link = el('a', subjectTitle(row));
            link.href = '#' + row.id;
            return link;
        });
        const current = products[state.product];
        if (current && !template && state.car === 'ducato' && /\bXBO\b/i.test(current.name)) {
            const manual = el('a', 'Åbn XBO-manualen · PDF');
            manual.href = one('#manual-xbo .ag-manual-actions a').href;
            anchors.unshift(manual);
        }
        one('.ag-guide-links', box).replaceChildren(...anchors);
        box.hidden = !anchors.length;
    }

    const subjectButtons = all('[data-group]');
    const groups = all('[data-topics]');
    const subjectInput = one('#azig-topic-search');
    const subjectMap = new Map(subjects.map(row => [row.id, row]));
    const searchableText = new Map(subjects.map(row => [row, normalize(
        [subjectTitle(row), row.dataset.terms, one('.ag-topic-text', row).textContent].join(' ')
    )]));
    function filterSubjects(group, words = '') {
        const terms = normalize(words).split(' ').filter(Boolean);
        const preferred = taskAliases.get(terms.join(''));
        let count = 0;
        subjectButtons.forEach(btn => btn.setAttribute('aria-pressed', String(btn.dataset.group === group)));
        groups.forEach(section => {
            let visible = 0;
            all('.ag-topic', section).forEach(row => {
                const match = (!group || group === section.dataset.topics) &&
                    (row.id === 'guide-' + preferred || terms.every(term => searchableText.get(row).includes(term)));
                row.hidden = !match;
                if (match) visible++;
            });
            section.hidden = !visible;
            count += visible;
        });
        one('.ag-no-topic').hidden = count > 0;
        one('#azig-topic-count').textContent = count + (count === 1 ? ' vejledning' : ' vejledninger');
    }
    function openSubject(row, update) {
        if (!row || root.classList.contains('ag-wait')) return;
        subjectInput.value = '';
        filterSubjects(row.parentElement.dataset.topics);
        subjects.forEach(other => { other.open = other === row; });
        if (update) {
            const url = guideURL();
            url.hash = row.id;
            try { history.replaceState(history.state, '', url); } catch { /* Local previews. */ }
        }
        jump(one('summary', row));
    }
    if (subjects.length) {
        filterSubjects(subjectButtons[0].dataset.group);
        subjectButtons.forEach(btn => btn.addEventListener('click', () => {
            subjectInput.value = '';
            filterSubjects(btn.dataset.group);
        }));
        subjectInput.addEventListener('input', () => {
            const value = subjectInput.value.trim();
            filterSubjects(value ? '' : subjectButtons[0].dataset.group, value);
        });
        one('.ag-no-topic button').addEventListener('click', () => {
            subjectInput.value = '';
            filterSubjects(subjectButtons[0].dataset.group);
            subjectInput.focus();
        });
        root.addEventListener('click', event => {
            const link = event.target.closest('a[href^="#guide-"]');
            if (!link || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
            const row = subjectMap.get(link.hash.slice(1));
            if (row) { event.preventDefault(); openSubject(row, true); }
        });
        subjects.forEach(row => {
            one('.ag-topic-share', row).addEventListener('click', () => {
                const url = guideURL(true);
                url.hash = row.id;
                copyLink(url.href, one('[role=status]', row));
            });
            one('.ag-topic-print', row).addEventListener('click', async () => {
                if (root.classList.contains('ag-wait')) return;
                await Promise.all(all('img', row).map(img => {
                    img.loading = 'eager';
                    return img.decode ? img.decode().catch(() => {}) : Promise.resolve();
                }));
                if (!row.open || row.hidden || row.parentElement.hidden || root.classList.contains('ag-wait')) return;
                root.classList.add('ag-printing');
                row.classList.add('ag-print-this');
                try { window.print(); } finally {
                    row.classList.remove('ag-print-this');
                    root.classList.remove('ag-printing');
                }
            });
        });
        window.addEventListener('hashchange', () => openSubject(subjectMap.get(location.hash.slice(1)), false));
    }

    const catalogue = one('#azig-items');
    if (catalogue) {
        const byId = new Map(itemIndex.map(hit => [hit.id, hit]));
        const rows = recent.map(id => byId.get(String(id))).filter(Boolean);
        const field = one('#azig-filter-field');
        const expand = one('#azig-expand');
        const filter = one('#azig-filter');
        function draw() {
            const matches = !filter.hidden && field.value.trim() ? new Set(results(field.value, true)) : null;
            const found = filter.hidden ? rows.slice(0, 3) : matches ? rows.filter(row => matches.has(row)) : rows;
            one('#azig-total').textContent = found.length ? found.length + ' af ' + rows.length + ' varer' :
                matches?.size ? 'Varen har særlige forbehold. Søg øverst på siden, før du begynder.' :
                    'Ingen match. Prøv varenummeret fra din ordre.';
            catalogue.replaceChildren(...found.map(hit => {
                const item = products[hit.id];
                const link = el('a', '');
                link.href = '?vare=' + hit.id + '#montering';
                link.append(el('strong', item.name), el('small', [item.variant, item.sku ? 'Varenr. ' + item.sku : ''].filter(Boolean).join(' · ')));
                link.addEventListener('click', event => {
                    if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
                    event.preventDefault();
                    select(hit);
                });
                return link;
            }));
        }
        field.addEventListener('input', draw);
        expand.addEventListener('click', () => {
            filter.hidden = !filter.hidden;
            field.value = '';
            expand.setAttribute('aria-expanded', String(!filter.hidden));
            expand.firstChild.textContent = filter.hidden ? 'Vis alle ' + rows.length + ' varer ' : 'Vis færre ';
            one('#azig-latest').textContent = filter.hidden ? 'Senest tilføjede varer' : 'Find din vare';
            draw();
            if (!filter.hidden) field.focus({ preventScroll: true });
        });
        draw();
    }

    const type = devices.some(b => b.dataset.device === params.get('type')) ? params.get('type') : '';
    const ambiguous = ['vare', 'bil', 'type'].some(key => params.getAll(key).length > 1)
        || Array.from(params.keys()).some(key => /^(?:vare|bil|type)\[/.test(key));
    const missing = ambiguous || (params.has('vare') && !has(products, params.get('vare')))
        || (params.has('bil') && !has(cars, params.get('bil')))
        || (params.has('vare') && params.has('bil') && !cars[params.get('bil')].products.includes(Number(params.get('vare'))))
        || (!params.has('vare') && !params.has('bil') && params.has('type') && !type);
    const product = missing ? '' : params.get('vare') || '';
    let car = missing ? '' : params.get('bil') || '';
    if (product && !car) {
        const choices = related(product);
        car = choices.length === 1 ? choices[0].id : '';
    }
    choose(car, product, product || car ? '' : type, true, missing);
    if (car || product) {
        input.value = cars[car]?.title || products[product].name;
        clear.hidden = false;
    }
    root.classList.add('ag-ready');
    if (subjectMap.has(location.hash.slice(1))) {
        requestAnimationFrame(() => openSubject(subjectMap.get(location.hash.slice(1)), false));
    }
})();
