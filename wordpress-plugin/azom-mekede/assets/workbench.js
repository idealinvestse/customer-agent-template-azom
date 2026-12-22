(() => {
    'use strict';
    const root = document.querySelector('.mk[data-status-nonce]');
    if (!root) return;

    const differences = root.querySelector('[data-only-changes]');
    if (differences) {
        differences.hidden = false;
        const toggle = differences.querySelector('input');
        const update = () => {
            for (const row of root.querySelectorAll('[data-difference="0"]')) row.hidden = toggle.checked;
        };
        toggle.addEventListener('change', update);
        update();
    }

    const filterToggle = root.querySelector('.mk-filter-toggle');
    if (filterToggle) {
        const form = filterToggle.closest('form');
        const initial = filterToggle.textContent;
        form.classList.add('mk-compact');
        filterToggle.hidden = false;
        filterToggle.addEventListener('click', () => {
            const expanded = !form.classList.toggle('mk-compact');
            filterToggle.setAttribute('aria-expanded', String(expanded));
            filterToggle.textContent = expanded ? 'Färre filter' : initial;
            if (expanded) form.querySelector('[name="kind"]')?.focus();
        });
    }

    document.addEventListener('keydown', event => {
        if (event.defaultPrevented || event.isComposing || event.repeat || event.ctrlKey || event.metaKey ||
            event.altKey || event.shiftKey || event.target.closest?.('input,textarea,select,button,[contenteditable],[role="textbox"],[role="dialog"]')) return;
        if (event.key === '/') {
            const search = root.querySelector('.mk-search input');
            if (search) {
                event.preventDefault();
                search.focus();
                search.select();
            }
        } else if (['j', 'k'].includes(event.key)) {
            const link = root.querySelector('[data-near="' + event.key + '"]');
            if (link) {
                event.preventDefault();
                link.click();
            }
        }
    });
    if (location.hash === '#mk-editor') {
        const panel = root.querySelector('#mk-editor');
        if (panel) {
            panel.open = true;
            panel.scrollIntoView({block: 'start'});
        }
    }

    const settings = root.querySelector('.mk-settings');
    const preview = settings?.querySelector('[data-preview-rules]');
    if (preview && window.ajaxurl && typeof fetch === 'function') {
        const output = settings.querySelector('[data-rule-output]');
        const syncBrands = () => {
            settings.querySelector('[data-brands]').hidden = settings.elements.auto_scope.value !== 'selected';
        };
        settings.elements.auto_scope.addEventListener('change', syncBrands);
        syncBrands();
        preview.hidden = false;
        let version = 0;
        settings.addEventListener('input', () => {
            version++;
            if (output.textContent) output.textContent = 'Formuläret har ändrats. Prova det nya urvalet igen.';
        });
        preview.addEventListener('click', async () => {
            const current = ++version;
            preview.disabled = true;
            output.textContent = 'Kontrollerar katalogen…';
            try {
                const endpoint = new URL(window.ajaxurl, window.location.href);
                if (endpoint.origin !== window.location.origin) throw new Error();
                // Do not serialize the credentials or account settings, even in a local admin preview.
                const body = new URLSearchParams({action: 'azmk_preview', nonce: preview.dataset.previewRules});
                for (const field of settings.querySelectorAll('[name="scope_present"], [name="rules"], [name^="auto_"]')) {
                    if (field.type !== 'checkbox' || field.checked) body.append(field.name, field.value);
                }
                const res = await fetch(endpoint.href, {method: 'POST', credentials: 'same-origin', body, cache: 'no-store', redirect: 'error'});
                const result = await res.json();
                if (version !== current) return;
                if (!res.ok || !result.success) {
                    output.textContent = result.data?.message || 'Kunde inte läsa katalogen.';
                    return;
                }
                const data = result.data;
                const line = document.createElement('p');
                line.textContent = data.checked + ' granskade källor. ' + data.changed + ' kopplingar skulle ändras, ' +
                    data.conflicts + ' har motstridiga regler. ' + data.skipped + ' rader är skyddade från regeländringar.';
                const count = document.createElement('strong');
                count.textContent = data.eligible + ' nya spelare matchar urvalet före budgetkontroll.';
                output.replaceChildren(line, count);
                for (const [key, title] of [['collisions', 'Motstridiga regler'], ['examples', 'Exempel på ändringar'], ['candidates', 'Exempel på spelare']]) {
                    if (!data[key]?.length) continue;
                    const group = document.createElement('details');
                    const label = document.createElement('summary');
                    label.textContent = title;
                    group.append(label);
                    const list = document.createElement('ul');
                    for (const value of data[key]) {
                        const li = document.createElement('li');
                        li.textContent = value;
                        list.append(li);
                    }
                    group.append(list);
                    group.open = key === 'collisions';
                    output.append(group);
                }
            } catch {
                if (version === current) output.textContent = 'Kunde inte kontrollera urvalet. Inga ändringar har sparats.';
            } finally {
                preview.disabled = false;
            }
        });
    }

    const sheet = root.querySelector('.mk-prices');
    if (!sheet) return;
    const rows = new Map([...sheet.querySelectorAll('[data-price-id]')].map(row => [row.dataset.priceId, {
        row, price: row.querySelector('[data-price]'), stock: row.querySelector('[data-stock]'),
        check: row.querySelector('[data-price-check]')
    }]));
    if (!rows.size) return;
    const sync = () => {
        let count = 0;
        for (const {row, check, price, stock} of rows.values()) {
            row.classList.toggle('mk-selected', check.checked);
            price.required = stock.required = check.checked;
            if (check.checked) count++;
        }
        sheet.querySelector('[data-price-count]').textContent = count + ' av ' + rows.size + ' redigerbara rader valda';
        sheet.querySelector('button[type="submit"]').disabled = !count || !!sheet.dataset.busy;
    };
    for (const r of rows.values()) {
        for (const field of [r.price, r.stock]) {
            field.addEventListener('input', () => { r.check.checked = true; sync(); });
        }
        r.check.addEventListener('change', sync);
    }
    sync();
    window.addEventListener('pageshow', sync);

    // Paste is an all-or-nothing local preview. Only the signed review form can submit a change.
    const paste = root.querySelector('[data-paste]');
    paste.hidden = false;
    const status = paste.querySelector('[data-paste-status]');
    const input = paste.querySelector('[data-paste-rows]');
    paste.querySelector('[data-paste-apply]').addEventListener('click', () => {
        const lines = input.value.replace(/^\uFEFF/, '').split(/\r\n?|\n/);
        const pending = new Map();
        const errors = [];
        for (const [i, line] of lines.entries()) {
            if (!line.trim()) continue;
            const fields = line.split(line.includes('\t') ? '\t' : ';').map(v => v.trim());
            if (!i && fields.length === 3 && /^MEKEDE-ID$/i.test(fields[0]) &&
                /^Pris( i DKK)?$/i.test(fields[1]) && /^Saldo( i st)?$/i.test(fields[2])) continue;
            const id = fields[0].replace(/^#/, '');
            const price = fields[1] || '';
            const stock = fields[2] || '';
            const tag = 'Rad ' + (i + 1) + ' · ';
            if (fields.length !== 3) errors.push(tag + 'Använd tre kolumner.');
            else if (!/^\d+$/.test(id) || !rows.has(id)) errors.push(tag + 'ID saknas bland sidans redigerbara utkast.');
            else if (pending.has(id)) errors.push(tag + 'Samma MEKEDE-ID förekommer flera gånger.');
            else if (!/^(?:0|[1-9]\d{0,7})(?:[.,]\d{1,2})?$/.test(price) || Number(price.replace(',', '.')) <= 0 ||
                !/^(?:0|[1-9]\d{0,7})$/.test(stock)) errors.push(tag + 'Kontrollera pris i DKK och helt saldo.');
            else pending.set(id, {price, stock});
        }
        if (errors.length || !pending.size) {
            status.className = 'mk-note mk-warning';
            status.textContent = (errors.slice(0, 5).join(' ') || 'Klistra först in värden.') + ' Tabellen är oförändrad.';
            return;
        }
        const overwrites = [...pending.keys()].some(id => {
            const r = rows.get(id);
            return r.price.value !== r.price.defaultValue || r.stock.value !== r.stock.defaultValue;
        });
        if (overwrites && !window.confirm('Ersätta dina osparade värden på de matchande raderna?')) return;
        for (const [id, values] of pending) {
            const r = rows.get(id);
            r.price.value = values.price;
            r.stock.value = values.stock;
            r.check.checked = true;
        }
        input.value = '';
        sync();
        sheet.dispatchEvent(new Event('input', {bubbles: true}));
        status.className = 'mk-note mk-info';
        status.textContent = pending.size + ' rader ifyllda. Kontrollera alla markerade rader och förhandsgranska innan du sparar.';
    });

    paste.querySelector('[data-paste-file]').addEventListener('click', () => {
        const lines = ['MEKEDE-ID;Pris i DKK;Saldo i st'];
        for (const [id, r] of rows) {
            if (!/^\d+$/.test(id)) continue;
            const price = r.price.defaultValue;
            const stock = r.stock.defaultValue;
            lines.push([id, /^\d+(?:[.,]\d{1,2})?$/.test(price) ? price : '', /^\d+$/.test(stock) ? stock : ''].join(';'));
        }
        const file = new Blob(['\uFEFF' + lines.join('\r\n') + '\r\n'], {type: 'text/csv;charset=utf-8'});
        const a = document.createElement('a');
        a.href = URL.createObjectURL(file);
        a.download = 'azom-pris-och-lager.csv';
        a.click();
        window.setTimeout(() => URL.revokeObjectURL(a.href), 5000);
    });
})();
