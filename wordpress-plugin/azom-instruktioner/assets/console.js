/* wp-admin only. Text from products, posts and AJAX is never inserted as HTML. */
(() => {
    'use strict';
    const root = document.getElementById('azig-console');
    if (!root) return;
    const one = (selector, scope = root) => scope.querySelector(selector);
    const all = (selector, scope = root) => Array.from(scope.querySelectorAll(selector));
    const create = (tag, text, cls = '') => {
        const node = document.createElement(tag);
        node.textContent = text;
        if (cls) node.className = cls;
        return node;
    };
    const normalize = s => String(s).normalize('NFD').toLowerCase().replace(/\p{M}/gu, '')
        .replace(/ø/g, 'o').replace(/æ/g, 'ae').replace(/volkswagen/g, 'vw')
        .replace(/[^a-z0-9]+/g, ' ').trim();
    const matches = (text, words) => words.every(w => text.includes(w) || text.replaceAll(' ', '').includes(w));
    let toastTimer;
    const inform = text => {
        const box = one('.azic-toast');
        box.textContent = text;
        clearTimeout(toastTimer);
        toastTimer = setTimeout(() => { box.textContent = ''; }, 3800);
    };
    all('[data-copy]').forEach(button => button.addEventListener('click', async () => {
        try {
            await navigator.clipboard.writeText(button.dataset.copy);
            inform('Länken är kopierad.');
        } catch {
            window.prompt('Kopiera länken', button.dataset.copy);
        }
    }));

    const finder = one('.azic-lookup');
    if (finder) {
        const field = one('input', finder);
        const menu = one('#azic-results');
        const entries = JSON.parse(one('#azic-lookup-data').textContent).map(
            ([title, caption, type, url, words, id = '']) => ({
                title, caption, type, url, name: normalize(title), key: normalize(id),
                text: normalize([title, caption, type, words, id].join(' ')),
            })
        );
        let hits = [];
        let active = -1;
        const highlight = next => {
            if (menu.children[active]) menu.children[active].setAttribute('aria-selected', 'false');
            active = next;
            const target = menu.children[active];
            if (!target) { field.removeAttribute('aria-activedescendant'); return; }
            target.setAttribute('aria-selected', 'true');
            field.setAttribute('aria-activedescendant', target.id);
            target.scrollIntoView({ block: 'nearest' });
        };
        const close = () => {
            menu.hidden = true;
            highlight(-1);
            field.setAttribute('aria-expanded', 'false');
        };
        const show = () => {
            const query = normalize(field.value);
            if (!query) { close(); return; }
            const exact = field.value.trim().toLowerCase();
            const words = query.split(' ');
            const score = e => (e.caption.toLowerCase() === exact && e.type === 'Produkter' ? 120 : 0) +
                (e.key === query ? 65 : 0) + (e.name === query ? 50 : 0) +
                (e.type === 'Guider' && e.name.includes(query) ? 8 : 0) +
                (e.name.startsWith(query) ? 15 : e.name.includes(query) ? 10 : 0);
            hits = entries.filter(e => matches(e.text, words)).sort((a, b) => score(b) - score(a)).slice(0, 9);
            highlight(-1);
            menu.replaceChildren(...hits.map((item, index) => {
                const option = create('div', '');
                option.id = 'azic-option-' + index;
                option.setAttribute('role', 'option');
                option.setAttribute('aria-selected', 'false');
                option.append(create('strong', item.title), create('small', [item.type, item.caption].filter(Boolean).join(' · ')));
                option.addEventListener('click', () => location.assign(item.url));
                return option;
            }));
            if (!hits.length) {
                const empty = create('div', 'Inga träffar. Prova modellnamn eller artikelnummer.');
                empty.setAttribute('role', 'option');
                empty.setAttribute('aria-disabled', 'true');
                menu.append(empty);
            }
            menu.hidden = false;
            field.setAttribute('aria-expanded', 'true');
        };
        field.addEventListener('input', show);
        field.addEventListener('click', show);
        field.addEventListener('keydown', e => {
            if (e.isComposing) return;
            if (e.key === 'Escape') { e.preventDefault(); close(); }
            if (e.key === 'Tab') close();
            if (e.key === 'Enter' && !menu.hidden && hits.length) {
                e.preventDefault();
                location.assign(hits[Math.max(active, 0)].url);
            }
            if (['ArrowDown', 'ArrowUp'].includes(e.key)) {
                e.preventDefault();
                if (menu.hidden) show();
                if (hits.length) highlight(e.key === 'ArrowDown' ? (active + 1) % hits.length :
                    active <= 0 ? hits.length - 1 : active - 1);
            }
        });
        document.addEventListener('keydown', e => {
            if (e.key === '/' && !e.metaKey && !e.ctrlKey && !e.altKey &&
                !e.target.closest('input,textarea,select,[contenteditable=true]')) {
                e.preventDefault(); field.focus();
            }
        });
        document.addEventListener('pointerdown', e => { if (!finder.contains(e.target)) close(); });
        document.addEventListener('focusin', e => { if (!finder.contains(e.target)) close(); });
    }

    all('.azic-list').forEach(section => {
        const rows = all('[data-flags]', section);
        const field = one('input[type=search]', section);
        const filter = one('.azic-filters select', section);
        const limit = Number(section.dataset.limit);
        const pages = one('.azic-pages', section);
        const found = one('.azic-found', section);
        const prev = one('[data-page="-1"]', section);
        const next = one('[data-page="1"]', section);
        let selected = [];
        let page = 0;
        const draw = () => {
            const query = normalize(field.value);
            const exact = field.value.trim().toLowerCase();
            const bySku = exact && rows.some(row => row.dataset.sku?.toLowerCase() === exact);
            const words = query.split(' ');
            selected = rows.filter(row => (!filter.value || row.dataset.flags.split(' ').includes(filter.value)) &&
                (bySku ? row.dataset.sku?.toLowerCase() === exact :
                    matches(normalize(row.dataset.index + ' ' + row.textContent), words)));
            const count = selected.length;
            const length = Math.ceil(count / limit);
            page = Math.max(0, Math.min(page, length - 1));
            const visible = new Set(selected.slice(page * limit, (page + 1) * limit));
            rows.forEach(row => row.hidden = !visible.has(row));
            found.textContent = count + ' av ' + rows.length;
            one('.azic-list-empty', section).hidden = count > 0;
            pages.hidden = length < 2;
            one('span', pages).textContent = 'Sida ' + (page + 1) + ' av ' + length;
            prev.disabled = page < 1;
            next.disabled = page + 1 >= length;
        };
        const reset = () => { page = 0; draw(); };
        field.addEventListener('input', reset);
        filter.addEventListener('change', reset);
        one('.azic-clear', section).addEventListener('click', () => {
            field.value = ''; filter.value = ''; reset(); field.focus();
        });
        [prev, next].forEach(b => b.addEventListener('click', () => {
            page += Number(b.dataset.page);
            draw();
            section.scrollIntoView({ block: 'start' });
            field.focus({ preventScroll: true });
        }));
        draw();
        if (!section.dataset.probe) return;
        const status = one('#azic-link-status');
        const batch = one('[data-batch]');
        const cancel = one('[data-cancel]');
        let running = false;
        let cancelled = false;
        const probe = async (buttons, review = '') => {
            if (running) return;
            if (!buttons.length) { status.textContent = 'Inga externa länkar i urvalet.'; return; }
            running = true;
            cancelled = false;
            let checked = 0;
            let issues = 0;
            cancel.hidden = buttons.length === 1;
            const controls = [batch, field, filter, ...all('[data-test],[data-verify]', section)];
            controls.forEach(b => b.disabled = true);
            try {
                for (const button of buttons) {
                    if (cancelled) break;
                    const row = button.closest('[data-flags]');
                    const confirmButton = one('[data-verify]', row);
                    status.textContent = review ? 'Sparar kontrollen…' :
                        'Testar ' + (checked + 1) + ' av ' + buttons.length + ' · ' + one('.azic-title', row).textContent;
                    if (!review) button.textContent = 'Testar…';
                    try {
                        const body = new URLSearchParams({ action: 'azig_probe', nonce: section.dataset.probe, key: button.dataset.test });
                        if (review) body.set('review', review);
                        const response = await fetch(window.ajaxurl, {
                            method: 'POST', credentials: 'same-origin', body, signal: AbortSignal.timeout(16000),
                        });
                        if (!response.ok) throw new Error();
                        const result = await response.json();
                        if (!result.success) throw new Error();
                        const { status: state, result: title, time } = result.data;
                        const flags = row.dataset.flags.split(' ').filter(k => ['manuals', 'cars'].includes(k));
                        flags.push(state);
                        if (result.data.confirmed) flags.push('verified');
                        confirmButton.dataset.verify = result.data.review || '';
                        confirmButton.hidden = !result.data.review;
                        if (state !== 'ok') { flags.push('check'); issues++; }
                        row.dataset.flags = flags.join(' ');
                        one('.azic-result', row).replaceChildren(create('span', title, 'azic-chip azic-' + state), create('small', time));
                        checked++;
                    } finally { button.textContent = 'Testa'; }
                }
                status.textContent = review ? 'Länken har markerats som verifierad separat.' :
                    (cancelled ? 'Avbrutet. ' : '') + checked + ' testade · ' + issues + ' att följa upp.';
            } catch {
                status.textContent = review ? 'Kontrollen kunde inte sparas. Ladda om sidan och kontrollera senaste resultatet.' :
                    'Testet avbröts efter ' + checked + ' länkar. Ladda om sidan och försök igen.';
            } finally {
                running = false;
                controls.forEach(b => b.disabled = false);
                cancel.hidden = true;
                draw();
            }
        };
        all('[data-test]', section).forEach(b => b.addEventListener('click', () => probe([b])));
        all('[data-verify]', section).forEach(b => b.addEventListener('click', () => {
            const row = b.closest('[data-flags]');
            if (b.dataset.verify && window.confirm('Har du öppnat länken och kontrollerat att innehållet stämmer?\n\n' +
                one('.azic-title', row).textContent.trim())) {
                void probe([one('[data-test]', row)], b.dataset.verify);
            }
        }));
        batch.addEventListener('click', () => probe(selected.map(row => one('[data-test]', row)).filter(Boolean)));
        cancel.addEventListener('click', () => {
            cancelled = true;
            status.textContent = 'Avbryter efter länken som testas nu…';
        });
    });

    const chart = one('.azic-chart');
    if (chart) {
        const metric = one('select', chart);
        metric.addEventListener('change', () => {
            all('[data-series]', chart).forEach(plot => plot.hidden = plot.dataset.series !== metric.value);
        });
    }
    const form = one('form.azic-dirty');
    if (form) {
        const current = () => new URLSearchParams(new FormData(form)).toString();
        const original = current();
        let dirty = false;
        const field = name => form.elements.namedItem(name);
        const retention = one('[data-retention]', form);
        const message = one('.azic-save [role=status]', form);
        function update() {
            dirty = current() !== original;
            if (message) message.textContent = dirty ? 'Osparade ändringar' : 'Inställningarna gäller azom.dk';
            if (retention) {
                const shorter = Number(field('retention').value) < Number(retention.dataset.retention);
                retention.hidden = !shorter;
                field('confirmed').required = shorter;
                if (!shorter) field('confirmed').checked = false;
                dirty = current() !== original;
            }
            all('[data-demo]', form).forEach(el => el.textContent = field(el.dataset.demo).value);
        }
        form.addEventListener('input', update);
        form.addEventListener('change', update);
        form.addEventListener('reset', () => setTimeout(update, 0));
        window.addEventListener('beforeunload', e => {
            if (dirty) { e.preventDefault(); e.returnValue = ''; }
        });
        document.addEventListener('submit', event => {
            if (event.defaultPrevented) return;
            if (event.target !== form && dirty) {
                event.preventDefault();
                inform('Spara eller ångra ändringarna först.');
            } else if (event.target === form) {
                dirty = false;
            }
        });
        const preview = one('#azic-preview');
        if (preview) {
            one('[data-preview]').addEventListener('click', () => {
                if (!form.reportValidity()) return;
                one('h3', preview).textContent = field('title').value;
                one('[data-intro]', preview).textContent = field('intro').value;
                one('[data-tip]', preview).textContent = field('note').value;
                const warning = one('[data-warning]');
                if (warning) one('[data-caution]', preview).replaceChildren(warning.cloneNode(true));
                one('ol', preview).replaceChildren(...field('steps').value.split(/\r?\n/).map(s => create('li', s)));
                preview.showModal();
            });
            one('[data-close]', preview).addEventListener('click', () => preview.close());
            form.addEventListener('submit', e => {
                const lines = field('steps').value.split(/\r?\n/);
                if (lines.length < 2 || lines.length > 14 || lines.some(s => !s.trim() || Array.from(s).length > 1100)) {
                    e.preventDefault();
                    inform('Ange 2–14 steg utan tomma rader, högst 1 100 tecken per rad.');
                    field('steps').focus();
                }
            });
        }
        update();
    }
    all('[data-confirm]').forEach(button => button.addEventListener('click', e => {
        if (button.form.reportValidity() && !window.confirm(button.dataset.confirm)) e.preventDefault();
    }));
})();
