(() => {
    'use strict';
    const form = document.querySelector('#mk-editor .mk-editor-form');
    if (!form) return;

    const fields = [...form.querySelectorAll('[data-editor-label]')];
    const byName = new Map(fields.map(field => [field.name, field]));
    const value = name => byName.get(name)?.value.trim() || '';
    const preview = form.querySelector('.mk-editor-serp');
    const review = form.querySelector('.mk-editor-review');
    const summary = form.querySelector('[data-editor-summary]');
    const diff = form.querySelector('[data-editor-diff]');
    const hints = form.querySelector('[data-editor-hints]');
    const conflicts = [...form.querySelectorAll('[data-editor-conflict]')];
    const replace = form.querySelector('[data-editor-replace]');
    const confirmReplace = form.elements.namedItem('replace_conflicts');
    const consent = form.elements.namedItem('consent');
    if (!preview || !review || !summary || !diff || !hints || !consent) return;

    // Text nodes only. Never copy product text into browser storage or a network request.
    const element = (tag, text) => {
        const node = document.createElement(tag);
        node.textContent = text;
        return node;
    };
    const delta = field => {
        const row = document.createElement('div');
        const head = document.createElement('div');
        head.className = 'mk-split';
        const label = field.dataset.editorLabel;
        const undo = element('button', 'Återställ');
        undo.type = 'button';
        undo.className = 'button-link';
        undo.setAttribute('aria-label', 'Återställ ' + label);
        undo.addEventListener('click', () => {
            field.value = field.defaultValue;
            field.dispatchEvent(new Event('input', {bubbles: true}));
            field.focus();
        });
        head.append(element('strong', label), undo);
        const pair = document.createElement('div');
        pair.className = 'mk-pair mk-diff';
        for (const [tag, title, text] of [['del', 'Före', field.defaultValue], ['ins', 'Efter', field.value]]) {
            const side = document.createElement(tag);
            const content = element('span', text || '–');
            content.lang = 'da';
            side.append(element('small', title), content);
            pair.append(side);
        }
        row.append(head, pair);
        return row;
    };

    const check = () => {
        const notes = [];
        const title = value('title');
        const configuration = value('configuration');
        const copy = ['title', 'short', 'description', 'seo_title', 'seo_description'].map(value).join(' ');
        if (!/^AZOM\b/u.test(title)) notes.push('Börja produktnamnet med AZOM.');
        if (/\bKladde\b/iu.test(title)) notes.push('Byt arbetsnamn och kontrollera att produkten inte är en dubblett.');
        if (/\b(?:skjerm|skärm|kjøp|ditt|frakt|och|för|bilstereoanlegg)\b/iu.test(copy)) {
            notes.push('Kontrollera språket. Texten kan innehålla svenska eller norska ord.');
        }
        if (hints.dataset.kind === 'player' && !configuration) notes.push('En enda konfiguration måste väljas före publicering.');
        if (configuration.includes('|')) notes.push('Tecknet | i konfigurationen sparas som / för att hålla ihop utförandet.');
        const brand = value('vehicle[brand]');
        const model = value('vehicle[model]');
        if (!!brand !== !!model || (!model && value('vehicle[years]'))) {
            notes.push('Fyll i både bilmärke och bilmodell eller lämna alla tre passformsfält tomma.');
        }
        if (value('seo_title').length > 60 || value('seo_description').length > 155) {
            notes.push('Sökresultatet kan bli avkortat. Överväg en kortare SEO-titel eller metabeskrivning.');
        }
        const ram = configuration.match(/\b(\d+)\s*GB\s*RAM\b/i);
        const spec = value('specs[RAM]').match(/^(\d+)\s*GB$/i);
        if (ram && spec && ram[1] !== spec[1]) notes.push('Konfigurationen och specifikationerna anger olika mängd RAM.');
        hints.replaceChildren(...notes.map(text => element('li', text)));
        hints.parentElement.hidden = !notes.length;
    };

    const update = () => {
        const changed = fields.filter(field => field.value !== field.defaultValue);
        const affected = new Set(changed.map(field => field.name));
        if (changed.some(field => /^(?:vehicle|specs)\[/.test(field.name))) affected.add('description');
        for (const field of fields) {
            const label = field.closest('label');
            label.classList.toggle('mk-editor-modified', changed.includes(field));
            const counter = label.querySelector('[data-editor-count]');
            if (counter) counter.textContent = field.value.length + ' av ' + field.maxLength + ' tecken';
        }
        for (const node of preview.querySelectorAll('[data-editor-seo]')) {
            node.textContent = value(node.dataset.editorSeo) || '–';
        }
        preview.hidden = false;
        if (replace && confirmReplace) {
            const affectedConflicts = conflicts.filter(node => affected.has(node.dataset.editorConflict));
            replace.hidden = !affectedConflicts.length;
            confirmReplace.required = !replace.hidden;
            if (replace.hidden) confirmReplace.checked = false;
            replace.querySelector('[data-editor-affected]').textContent = affectedConflicts.map(node => node.textContent).join(' ');
        }
        const heading = changed.length === 1 ? '1 ändrat fält' : changed.length + ' ändrade fält';
        if (heading !== summary.textContent) summary.textContent = heading;
        diff.replaceChildren(...changed.map(delta));
        review.hidden = !changed.length;
        check();
        if (!changed.length && !consent.checked && !confirmReplace?.checked) {
            queueMicrotask(() => form.dispatchEvent(new Event('mk:editor-clean')));
        }
    };
    form.addEventListener('input', event => {
        if (event.target.matches('[data-editor-label]')) {
            consent.checked = false;
            if (confirmReplace) confirmReplace.checked = false;
        }
        update();
    });
    if (confirmReplace) {
        new MutationObserver(() => {
            if (!form.hasAttribute('aria-busy')) confirmReplace.checked = false;
        }).observe(form, {attributes: true, attributeFilter: ['aria-busy']});
    }
    update();
})();
