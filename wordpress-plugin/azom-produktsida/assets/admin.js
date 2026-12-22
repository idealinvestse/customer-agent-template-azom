(() => {
    'use strict';
    const form = document.getElementById('azpa-editor');
    if (!form) return;
    const version = document.currentScript?.src ? new URL(document.currentScript.src).search : '';
    const find = selector => form.querySelector(selector);
    const all = selector => [...form.querySelectorAll(selector)];
    const product = find('#azpa-product');
    const language = find('[name="azp[lang]"]');
    const style = find('#azpa-style');
    const mode = find('#azpa-mode');
    const scene = find('#azpa-scene');
    const width = find('#azpa-width');
    const height = find('#azpa-height');
    const deviceHeights = {320:568,360:740,375:667,390:844,412:915,768:1024};
    const bar = find('#azpa-bar');
    const barControl = find('#azpa-bar-control');
    const preview = find('.azpa-preview');
    const expand = find('#azpa-expand');
    const status = find('#azpa-status');
    const canvas = find('.azpa-canvas');
    const frame = find('iframe');
    const dirty = find('#azpa-dirty');
    let timer, request, changed = false, editorLang = language.value;
    const currentId = product.value;
    const menu = all('[data-tab]');
    const warn = () => !changed || window.confirm('Osparade ändringar försvinner. Vill du fortsätta?');

    function resize() {
        const available = canvas.clientWidth;
        if (!available) return;
        const w = Number(width.value);
        const viewport = height.checked && deviceHeights[w];
        find('#azpa-height-control').hidden = !deviceHeights[w];
        const scale = Math.min(1, available / w, viewport ? canvas.clientHeight/viewport : 1);
        const h = viewport || Math.ceil(canvas.clientHeight / scale);
        frame.style.width = w + 'px';
        frame.style.height = h + 'px';
        frame.style.marginLeft = (available - w * scale) / 2 + 'px';
        frame.style.marginTop = Math.max(0,(canvas.clientHeight - h * scale) / 2) + 'px';
        frame.style.transform = 'scale(' + scale + ')';
    }
    function setLanguage(value) {
        editorLang = value;
        all('select[data-language]').forEach(s => s.value = value);
        all('[data-lang]').forEach(p => p.hidden = p.dataset.lang !== value);
    }
    function setStyle(value) {
        if (!value || value === 'original') return;
        style.value = value;
        all('[data-style]').forEach(p => p.hidden = p.dataset.style !== value);
    }
    async function update() {
        const controller = new AbortController();
        request = controller;
        const data = new FormData();
        for (const [k,v] of new FormData(form)) if (k.startsWith('azp[')) data.append(k, v);
        data.set('azp[lang]', editorLang);
        data.set('azp_layout', mode.value);
        data.set('azp_scene', scene.value);
        data.set('azp_preview', form.dataset.nonce);
        if (bar.checked) data.set('azp_bar','yes');
        if (height.checked) data.set('azp_device','yes');
        let reason = 'Kunde inte förhandsvisa. Ladda om sidan och kontrollera att du är inloggad.';
        try {
            const response = await fetch(form.dataset.view, {
                method: 'POST', credentials: 'same-origin', mode: 'same-origin',
                body: data, cache: 'no-store', signal: controller.signal
            });
            const json = await response.json();
            if (request !== controller) return;
            if (!response.ok || !json.success || typeof json.data?.html !== 'string') {
                if (typeof json.data === 'string') reason = json.data;
                throw new Error();
            }
            if (scene.value==='terms' && json.data.html.includes('class="azp-terms-answers"')) {
                let result;
                try {
                    const module = await import('./terms.js' + version);
                    result = await module.answers(form.dataset.terms,editorLang);
                } catch {
                    result = document.createElement('p');
                    result.textContent = editorLang==='nb' ? 'Åpne butikkens vilkår for å lese om frakt og retur.' :
                        'Åbn butikkens handelsbetingelser for at læse om fragt og retur.';
                    json.data.example = 'Villkoren kunde inte läsas på valt språk. Kunden får länken till hela sidan.';
                }
                if (controller.signal.aborted || request!==controller) return;
                json.data.html = json.data.html.replace(/<p class="azp-terms-status"[^>]*>[^<]*<\/p>/,'')
                    .replace('<div class="azp-terms-answers"></div>',()=>result.outerHTML);
            }
            frame.srcdoc = json.data.html;
            frame.hidden = false;
            const warning = find('[data-lang="' + editorLang + '"] .azpa-omitted');
            if (warning) {
                const omitted = json.data.omitted || [];
                warning.hidden = !omitted.length;
                warning.textContent = omitted.length ? 'Rad ' + omitted.join(', ') +
                    ' innehåller garantiuppgifter och visas inte bland säljpunkterna.' : '';
            }
            barControl.hidden = json.data.sticky === 'off';
            barControl.dataset.mobile = String(json.data.sticky === 'mobile');
            const lang = editorLang === 'da' ? 'Danska' : 'Norska';
            status.textContent = json.data.layout + ' · ' + json.data.origin +
                (json.data.layout === 'Original' ? ' · Temats egna texter' : ' · ' + lang);
            if (json.data.example) status.textContent += ' · ' + json.data.example;
            resize();
        } catch (error) {
            if (controller.signal.aborted || request !== controller) return;
            preview.classList.add('is-error');
            frame.hidden = true;
            status.textContent = reason;
        } finally {
            if (request === controller) {
                preview.classList.remove('is-loading');
                preview.removeAttribute('aria-busy');
            }
        }
    }
    function refresh(delay = 0) {
        clearTimeout(timer);
        if (request) request.abort();
        request = null;
        preview.classList.remove('is-error');
        preview.classList.add('is-loading');
        preview.setAttribute('aria-busy','true');
        status.textContent = 'Uppdaterar förhandsvisningen…';
        timer = setTimeout(update, delay);
    }
    function markChanged() {
        changed = true;
        dirty.textContent = 'Osparade ändringar';
        refresh(390);
    }
    function showTab(key) {
        menu.forEach(el => el.setAttribute('aria-pressed',String(key === el.dataset.tab)));
        all('[data-pane]').forEach(el => el.hidden = el.dataset.pane !== key);
        const old = mode.value;
        if (key === 'design') mode.value = style.value;
        if (key === 'store' || key === 'item') mode.value = '';
        if (old !== mode.value) refresh();
    }
    for (const button of menu) button.addEventListener('click',() => showTab(button.dataset.tab));
    if (location.hash === '#kontroll') showTab('audit');
    const images = find('#azpa-images');
    images?.addEventListener('click',async () => {
        const state = find('#azpa-image-state');
        images.disabled = true;
        state.textContent = 'Förbereder mindre bildfiler…';
        try {
            const response = await fetch(window.ajaxurl,{
                method:'POST', credentials:'same-origin',
                body:new URLSearchParams({action:'azp_mobile_images',nonce:images.dataset.nonce,
                    product_id:find('[name="product_id"]').value})
            });
            const result = await response.json();
            if (typeof result.data!=='string') throw Error();
            state.textContent = result.data;
            if (response.ok && result.success) refresh();
        } catch {
            state.textContent = 'Det gick inte att bekräfta bildkopiorna. Kontrollera anslutningen och försök igen.';
        } finally {
            images.disabled = false;
        }
    });
    const warrantyFilter = find('#azpa-warranty-search');
    if (warrantyFilter) {
        const rows = all('#azpa-warranty-list li');
        const count = find('#azpa-warranty-count');
        warrantyFilter.addEventListener('input',() => {
            const terms = warrantyFilter.value.toLocaleLowerCase().trim().split(/\s+/);
            let hits = 0;
            for (const row of rows) {
                const name = row.querySelector('a').textContent.toLocaleLowerCase();
                row.hidden = !terms.every(term => name.includes(term));
                if (!row.hidden) hits++;
            }
            count.textContent = hits + ' av ' + rows.length + ' produkter';
        });
        warrantyFilter.addEventListener('keydown', event => {
            if (event.key !== 'Enter') return;
            event.preventDefault();
            find('#azpa-warranty-list li:not([hidden]) a')?.focus();
        });
    }
    form.addEventListener('input',event => {
        const field = event.target;
        if (!field.name?.startsWith('azp[')) return;
        if (field === language) setLanguage(field.value);
        if (field.name === 'azp[default]' || field.name === 'azp[item][layout]' || field.name.startsWith('azp[categories]')) {
            mode.value = '';
            if (field.value !== 'inherit') setStyle(field.value);
        }
        if (field.closest('[data-style]')) mode.value = style.value;
        markChanged();
    });
    for (const select of all('select[data-language]')) select.addEventListener('change',() => {
        setLanguage(select.value);
        refresh();
    });
    style.addEventListener('change', () => {
        setStyle(style.value);
        mode.value = style.value;
        refresh();
    });
    mode.addEventListener('change', () => {
        setStyle(mode.value);
        refresh();
    });
    scene.addEventListener('change', () => refresh());
    for (const panel of all('[data-style]')) {
        const help = panel.querySelector('[data-choice-help]');
        if (!help) continue;
        const control = key => panel.querySelector('[name$="['+key+']"]');
        function explainChoices() {
            const notes = [];
            if (control('mobile_picker').checked && (!control('review_sheet').checked || !control('breakdown').checked)) {
                notes.push('Aktivera delpriser och snabbvyn för val för att visa produktval i köpöversikten.');
            }
            if (control('extras').value==='off') {
                notes.push('Tillbehör är dolda. Välj en lista eller ett rutnät under Köp och tillbehör.');
            } else {
                if (control('extra_filter').checked && Number(control('limit').value)<5) notes.push('Höj antalet tillbehör till minst fem för att kunna visa filtret.');
                if (control('inline_extras').checked && (!control('quickview').checked || control('add').value!=='bundle')) {
                    notes.push('Tillval i produkttexten behöver snabbvy för tillbehör och Välj och köp tillsammans.');
                }
                if (control('add').value!=='bundle') {
                    notes.push('Köpöversikt, tillbehörssummor och kameraråd kräver ”Välj och köp tillsammans” under Köp och tillbehör.');
                } else {
                    if (control('review_sheet').checked && !control('breakdown').checked) notes.push('Slå på visning av delpriser för att öppna valen i en snabbvy.');
                    if (control('compare_price').checked && !control('quickview').checked) notes.push('Slå på snabbvyn för tillbehör för att visa priset med och utan tillval.');
                }
            }
            help.textContent = notes.join(' ');
        }
        explainChoices();
        panel.addEventListener('change',explainChoices);
        for (const button of panel.querySelectorAll('button[data-scene]')) {
            button.addEventListener('click',()=>{
                scene.value = button.dataset.scene;
                mode.value = panel.dataset.style;
                if (scene.value === 'description' && Number(width.value) <= 900) {
                    width.value = '1366';
                    bar.checked = false;
                    resize();
                }
                refresh();
                if (preview.getBoundingClientRect().top>=innerHeight) {
                    preview.scrollIntoView({block:'start',behavior:'instant'});
                    scene.focus({preventScroll:true});
                }
            });
        }
    }
    height.addEventListener('change', () => {
        resize();
        refresh();
    });
    width.addEventListener('change', () => {
        resize();
        if (bar.checked && barControl.dataset.mobile === 'true' && Number(width.value) > 900) {
            bar.checked = false;
            refresh();
        }
    });
    bar.addEventListener('change', () => {
        if (bar.checked && barControl.dataset.mobile === 'true' && Number(width.value) > 900) {
            width.value = '390';
            resize();
        }
        refresh();
    });
    function toggleExpand() {
        const open = preview.classList.toggle('is-expanded');
        expand.setAttribute('aria-expanded',String(open));
        expand.textContent = open ? 'Förminska' : 'Förstora';
        for (const item of all('.azpa-toolbar, .azpa-settings')) item.inert = open;
        resize();
        expand.focus({preventScroll:true});
    }
    expand.addEventListener('click',toggleExpand);
    document.addEventListener('keydown',e => {
        if (e.key === 'Escape' && preview.classList.contains('is-expanded')) toggleExpand();
    });
    window.addEventListener('resize',resize);
    if (window.ResizeObserver) new ResizeObserver(resize).observe(canvas);

    const filter = find('#azpa-search');
    const entries = Array.from(product.options);
    filter.addEventListener('input',() => {
        const terms = filter.value.toLocaleLowerCase().trim().split(/\s+/);
        const hits = entries.filter(o => terms.every(t => o.text.toLocaleLowerCase().includes(t)));
        product.replaceChildren();
        if (filter.value.trim()) {
            product.add(entries.find(o => o.value === currentId));
            const count = new Option(hits.length ? hits.length + ' träffar' : 'Inga träffar','');
            count.disabled = true;
            product.add(count);
        }
        hits.forEach(o => { if (!filter.value.trim() || o.value !== currentId) product.add(o); });
        product.value = currentId;
    });
    filter.addEventListener('keydown', e => {
        if (e.key === 'Enter') { e.preventDefault(); product.focus(); }
    });
    product.addEventListener('change',() => {
        const id = product.value;
        if (!id || id === currentId) return;
        if (!warn()) {
            filter.value = '';
            filter.dispatchEvent(new Event('input'));
            return;
        }
        changed = false;
        const url = new URL(form.dataset.editor);
        url.searchParams.set('product_id',id);
        window.location.assign(url.href);
    });
    for (const picker of all('[data-picker]')) {
        const list = picker.querySelector('ul');
        const select = picker.querySelector('select');
        const prepareRow = row => {
            const remove = row.querySelector('button');
            const title = row.querySelector('span').textContent;
            remove.setAttribute('aria-label','Ta bort ' + title);
            remove.addEventListener('click',() => { row.remove(); select.focus(); markChanged(); });
            if (picker.dataset.picker !== 'picked') return;
            for (const [label,up] of [['Flytta upp',true],['Flytta ner',false]]) {
                const b = document.createElement('button');
                b.type = 'button';
                b.setAttribute('aria-label',label + ' ' + title);
                b.title = label;
                b.textContent = up ? '↑' : '↓';
                b.addEventListener('click',() => {
                    const neighbour = up ? row.previousElementSibling : row.nextElementSibling;
                    if (!neighbour) return;
                    if (up) neighbour.before(row);
                    else neighbour.after(row);
                    b.focus();
                    markChanged();
                });
                remove.before(b);
            }
        };
        [...list.children].forEach(prepareRow);
        select.addEventListener('change',() => {
            const id = select.value;
            const title = select.selectedOptions[0].textContent;
            select.value = '';
            if (!id || [...list.querySelectorAll('input')].some(i => i.value === id)) return;
            const row = document.createElement('li');
            const hidden = document.createElement('input');
            hidden.type = 'hidden';
            hidden.name = 'azp[item][' + picker.dataset.picker + '][]';
            hidden.value = id;
            const name = document.createElement('span');
            name.textContent = title;
            const remove = document.createElement('button');
            remove.type = 'button';
            remove.textContent = '×';
            row.append(hidden,name,remove);
            prepareRow(row);
            list.append(row);
            markChanged();
        });
    }
    for (const button of all('.azpa-suggest')) button.addEventListener('click',() => {
        const fields = [...button.closest('[data-lang]').querySelectorAll('[placeholder]')].filter(el =>
            el.placeholder && (el.name.endsWith('[title]') || el.name.endsWith('[highlights]')));
        if (fields.some(el => el.value) && !window.confirm('Ersätta visningsnamnet och säljpunkterna med förslagen?')) return;
        fields.forEach(el => el.value = el.placeholder.slice(0,el.maxLength));
        markChanged();
    });
    find('#azpa-reset').addEventListener('click',() => {
        if (!warn()) return;
        changed = false;
        window.location.reload();
    });
    form.addEventListener('submit',e => {
        if (e.submitter?.name === 'undo' && !window.confirm('Återställa hela tilläggets inställningar till föregående version?')) {
            e.preventDefault();
            return;
        }
        changed = false;
    });
    window.addEventListener('beforeunload',event => {
        if (!changed) return;
        event.preventDefault();
        event.returnValue = '';
    });
    resize();
    refresh();
})();
