(() => {
    const form = document.getElementById('azt-editor');
    if (!form) return;
    const {editing, language, sample, device} = form.elements;
    const lists = [...form.querySelectorAll('.azt-sort')].map(list => [list, [...list.children]]);
    const frame = form.querySelector('iframe');
    const message = form.querySelector('#azt-message');
    const hint = message.textContent;
    let timer, controller, dirty = false;

    function mark(value) {
        dirty = value;
        form.querySelector('#azt-dirty').textContent = dirty ? 'Osparade ändringar' : '';
    }

    function sizePreview() {
        const width = {desktop: 1120, tablet: 768, mobile: 390, small: 320}[device.value];
        const scale = Math.min(1, frame.parentElement.clientWidth / width);
        if (!scale) return;
        frame.style.width = width + 'px';
        frame.style.height = Math.ceil(frame.parentElement.clientHeight / scale) + 'px';
        frame.style.transform = 'scale(' + scale + ')';
    }
    new ResizeObserver(sizePreview).observe(frame.parentElement);

    function refresh() {
        for (const panel of form.querySelectorAll('[data-lang]')) {
            panel.hidden = panel.dataset.lang !== editing.value;
        }
        form.querySelector('#azt-preview-lang').textContent = editing.selectedOptions[0].textContent;
        clearTimeout(timer);
        controller?.abort();
        frame.style.opacity = '.55';
        timer = setTimeout(async () => {
            controller = new AbortController();
            const {signal} = controller;
            const data = new FormData(form);
            data.set('action', 'azom_tak_preview');
            try {
                const response = await fetch(window.ajaxurl, {method: 'POST', body: data, signal});
                const result = await response.json();
                if (signal.aborted) return;
                if (!result.success) {
                    message.textContent = result.data || 'Förhandsvisningen kunde inte uppdateras. Ladda om sidan.';
                    return;
                }
                frame.srcdoc = result.data;
                frame.style.opacity = '1';
                message.textContent = hint;
            } catch (error) {
                if (!signal.aborted) message.textContent = 'Kunde inte uppdatera exemplet. Kontrollera anslutningen.';
            }
        }, 330);
    }

    form.addEventListener('input', ({target}) => {
        if (target === device) return sizePreview();
        if (target === language) editing.value = language.value;
        if (!['sample','kind','editing'].includes(target.name)) mark(true);
        refresh();
    });
    for (const block of form.querySelectorAll('[data-state]')) {
        block.addEventListener('toggle', () => {
            if (!block.open || block.closest('[data-lang]').hidden) return;
            sample.value = block.dataset.state;
            refresh();
        });
        block.addEventListener('focusin', () => {
            if (sample.value !== block.dataset.state) {
                sample.value = block.dataset.state;
                refresh();
            }
        });
    }
    for (const button of form.querySelectorAll('[data-media]')) {
        button.addEventListener('click', () => {
            const picker = window.wp.media({
                title: 'Välj bild', button: {text: 'Använd bilden'}, library: {type: 'image'}, multiple: false
            });
            picker.on('select', () => {
                const url = picker.state().get('selection').first().get('url');
                if (!url.startsWith(button.dataset.media)) {
                    alert('Välj en bild som ligger på den här webbplatsen.');
                    return;
                }
                button.previousElementSibling.querySelector('input').value = '/' + url.slice(button.dataset.media.length);
                mark(true);
                refresh();
            });
            picker.open();
        });
    }
    form.addEventListener('click', event => {
        const button = event.target.closest('[data-move]');
        if (!button) return;
        const row = button.closest('li');
        const up = button.dataset.move === 'up';
        const sibling = up ? row.previousElementSibling : row.nextElementSibling;
        if (!sibling) return;
        if (up) sibling.before(row);
        else sibling.after(row);
        button.focus();
        mark(true);
        refresh();
    });
    form.querySelector('#azt-reset').addEventListener('click', () => {
        if (!confirm('Återställa texter och länkar för ' + editing.selectedOptions[0].textContent + '? Ändringen gäller först när du sparar.')) return;
        for (const field of form.querySelectorAll('[data-lang]:not([hidden]) :is(input,textarea)')) {
            field.value = field.name.startsWith('urls[') ? '' : field.placeholder;
        }
        mark(true);
        refresh();
    });
    form.querySelector('#azt-undo').addEventListener('click', () => {
        if (dirty && !confirm('Ångra alla osparade ändringar?')) return;
        form.reset();
        for (const [list, original] of lists) list.replaceChildren(...original);
        mark(false);
        sizePreview();
        refresh();
    });
    form.addEventListener('submit', () => mark(false));
    window.addEventListener('beforeunload', event => {
        if (dirty) {
            event.preventDefault();
            event.returnValue = true;
        }
    });
    refresh();
})();
