// Dashboard-only editing. No requests are issued until the administrator submits the form.
(() => {
    'use strict';
    const panel = document.getElementById('azdk-panel');
    if (!panel) return;
    const form = panel.querySelector('form');
    const q = selector => form.querySelector(selector);
    const all = selector => Array.from(form.querySelectorAll(selector));
    const rows = new Map();
    const groups = all('section[data-key]');
    const tabs = all('nav a');
    const search = q('#az-search');
    const changes = q('#az-changes');
    const status = q('#az-status');
    const sample = q('#az-sample');
    const device = q('#az-device');
    let preferredDevice = device.value;
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)');
    const presets = {
        soft: {desktop:90, mobile:80, curve:2, rise:2, fade:7, zoom:12, line:18, lift:1, blend:10, shift:1, pulse:7, offset:2, openfade:12, press:2},
        fast: {desktop:75, mobile:70, curve:1, rise:4, fade:13, zoom:20, lift:2, blend:16, shift:2, offset:4},
        fluid: {desktop:130, mobile:115, curve:4, rise:10, fade:26, zoom:45, line:55, lift:4, blend:32, shift:5, offset:9, openfade:36},
        default: {},
    };
    const dependencies = {
        rise:'entry', fade:'entry', threshold:'entry', blend:'photo', shift:'photo', pulse:'marker',
        delay:'wait', offset:'open', openfade:'open', buttonrise:'button', cap:'responsive', webp:'responsive', eager:'lazy',
    };
    const samples = {
        zoom:'zoom', line:'zoom', hover:'zoom', lift:'lift', lift_time:'lift', page:'page', menu:'menu',
        slider:'slider', photo:'photo', shift:'photo', blend:'photo', diagram:'diagram', marker:'marker',
        pulse:'marker', wait:'wait', delay:'wait', open:'open', offset:'open', openfade:'open',
        icons:'icons', press:'icons', drawer:'drawer', shade:'drawer', dark:'drawer', button:'button',
        buttonrise:'button', confirm:'confirm', entry:'entry', rise:'entry', fade:'entry', threshold:'entry',
    };
    const norm = s => s.toLocaleLowerCase('sv-SE').normalize('NFD').replace(/[\u0300-\u036f]/g,'');
    for (const btn of all('.az-compact button')) {
        btn.onclick = () => {
            const box = document.getElementById(btn.getAttribute('aria-controls'));
            const expanded = box.classList.toggle('expanded');
            btn.setAttribute('aria-expanded',String(expanded));
            if (expanded && box.id === 'az-preview-box') play();
        };
    }
    for (const el of all('.az-row')) {
        const id = el.dataset.id;
        const slider = el.querySelector('[data-start]');
        const number = el.querySelector('[type=number]');
        const check = el.querySelector('[type=checkbox]');
        const group = el.closest('section');
        const label = el.querySelector('.az-label').textContent;
        const index = norm(id + ' ' + label + ' ' + group.querySelector('h2').textContent + ' ' + (el.querySelector('small')?.textContent || ''));
        rows.set(id, {id, el, check, slider, number, group, label, index, scale:Number(slider?.dataset.scale || 1)});
    }

    const read = row => row.slider ? {on:row.check.checked, value:Number(row.slider.value)} : {on:row.check.checked};
    const values = () => Object.fromEntries([...rows].map(([key,row]) => [key,read(row)]));
    const saved = values();
    const on = key => rows.get(key).check.checked;
    const n = key => on(key) ? Number(rows.get(key).slider.value) : 0;
    const changed = row => row.check.checked !== saved[row.id].on ||
        (row.slider && Number(row.slider.value) !== saved[row.id].value);
    let dirty = false;
    let active = tabs.find(a => a.hash === location.hash) || tabs[0];
    const restore = (row, value) => {
        row.check.checked = value?.on ?? true;
        if (row.slider) row.slider.value = value?.value ?? row.slider.dataset.start;
        if (row.number) row.number.value = Number(row.slider.value) / row.scale;
    };
    const filter = () => {
        const words = norm(search.value.trim()).split(/\s+/);
        const filtering = changes.checked || search.value.trim() !== '';
        for (const tab of tabs) {
            if (!filtering && tab === active) tab.setAttribute('aria-current','location');
            else tab.removeAttribute('aria-current');
        }
        for (const row of rows.values()) {
            row.el.hidden = filtering
                ? (changes.checked && !changed(row)) || !words.every(word => row.index.includes(word))
                : '#' + row.group.id !== active.hash;
        }
        for (const group of groups) {
            group.hidden = !group.querySelector('.az-row:not([hidden])');
            group.querySelector('.az-heading .interactive').hidden = filtering;
        }
        q('#az-empty').hidden = groups.some(group => !group.hidden);
    };
    function choose(tab) {
        active = tab;
        changes.checked = false;
        search.value = '';
        filter();
    }
    tabs.forEach(tab => tab.addEventListener('click', event => {
        if (event.ctrlKey || event.metaKey || event.shiftKey) return;
        event.preventDefault();
        choose(tab);
        history.replaceState(null, '',tab.hash);
    }));
    q('#az-empty button').onclick = () => choose(tabs[0]);
    search.addEventListener('input', filter);
    search.addEventListener('keydown', event => { if (event.key === 'Enter') event.preventDefault(); });
    changes.addEventListener('change', filter);

    function presetValue(row, preset) {
        return preset[row.id] ?? Number(row.slider.dataset.start);
    }
    const adjustable = [...rows.values()].filter(r => r.slider && r.group.dataset.key !== 'near' && r.id !== 'dark');
    const presetButtons = all('[data-preset]');
    function sync() {
        let count = 0;
        for (const row of rows.values()) {
            const {el,check,number,slider,id,scale} = row;
            const different = Boolean(changed(row));
            count += different ? 1 : 0;
            el.classList.toggle('dirty',different);
            el.classList.toggle('off',!check.checked);
            if (number) {
                if (document.activeElement !== number) number.value = Number(slider.value) / scale;
                slider.setAttribute('aria-valuetext', (Number(slider.value)/scale).toLocaleString('sv-SE')+' '+slider.dataset.unit);
            }
            const label = el.querySelector('.az-status');
            if (label) label.textContent = check.checked ? 'På' : 'Av';
            const dependency = el.querySelector('.az-dependency');
            const dep = dependencies[id];
            let message = '';
            if (check.checked && row.group.dataset.key !== 'near' && id !== 'dark' && !on('motion')) {
                message = 'Pausad med huvudreglaget.';
            } else if (check.checked && dep && !on(dep)) {
                message = 'Kräver att ”' + rows.get(dep).label + '” är på.';
            }
            dependency.hidden = !message;
            dependency.textContent = message;
        }
        // Disabled controls can hide every difference between two or more presets.
        const matches = presetButtons.filter(btn => adjustable.every(row =>
            !row.check.checked || Number(row.slider.value) === presetValue(row, presets[btn.dataset.preset])
        ));
        for (const btn of presetButtons) {
            btn.setAttribute('aria-pressed',String(matches.length === 1 && matches[0] === btn));
        }
        dirty = count > 0;
        status.textContent = dirty ? count + (count === 1 ? ' osparad ändring' : ' osparade ändringar') : 'Inga osparade ändringar';
        q('#az-discard').hidden = !dirty;
        if (changes.checked) filter();
    }

    // Isolated examples. Keep only the newest animation while dragging a slider.
    const scene = q('.az-scene');
    const tile = q('.az-tile');
    const picture = q('.az-screen svg');
    const pin = q('.az-pin');
    const flyout = q('.az-flyout');
    const shade = q('.az-scrim');
    const bar = q('.az-progress');
    const plus = q('.az-detail i');
    const animations = [];
    let timer;
    function play(animate = true) {
        clearTimeout(timer);
        animations.splice(0).forEach(effect => effect.cancel());
        const id = sample.value;
        // The menu exists only on narrow screens. Keep the choice for other samples.
        device.disabled = id === 'menu';
        device.value = device.disabled ? 'mobile' : preferredDevice;
        const mobile = device.value === 'mobile';
        const percent = n(device.value);
        const disabled = !on('motion') || !percent || reduced.matches;
        const duration = key => disabled ? 0 : Math.round(n(key) * percent / 100);
        const curve = on('curve') && rows.get('curve').slider.selectedOptions[0].dataset.ease;
        const ease = curve || 'cubic-bezier(.2,.7,.25,1)';
        const effective = {zoom:'hover',lift:'lift_time'}[id] || id;
        const time = duration(effective);
        function run(el, frames, ms = time, easing = ease, options = {}) {
            if (!animate || !ms || !el.animate) return;
            animations.push(el.animate(frames,{duration:ms,easing,...options}));
        }
        const move = px => 'translateY('+px+'px)';
        const fade = key => 1 - n(key) / 100;
        const drawer = id === 'drawer' || id === 'menu';
        flyout.hidden = shade.hidden = !drawer;
        pin.hidden = id !== 'marker';
        bar.hidden = id !== 'wait' || disabled || !on('wait');
        flyout.querySelector('b').textContent = id === 'menu' ? 'Meny' : 'Varukorg';
        shade.style.opacity = id === 'menu' ? '.12' : n('dark') / 100;
        switch (id) {
            case 'zoom':
                run(picture,[{transform:'scale(1)'},{transform:'scale('+(1+n('zoom')/1000)+')'}],time,ease,{iterations:2,direction:'alternate'});
                run(q('.az-detail span'),[{transform:'scaleX(1)'},{transform:'scaleX('+(1+n('line')/100)+')'}],time,ease,{iterations:2,direction:'alternate'});
                break;
            case 'button':
            case 'lift':
                run(id==='lift' ? tile : plus,[{transform:'none'},{transform:move(-n(id==='lift'?'lift':'buttonrise'))}],time,ease,{iterations:2,direction:'alternate'});
                break;
            case 'drawer':
            case 'menu':
                run(shade,[{opacity:0},{opacity:Number(shade.style.opacity)}],id==='drawer'?duration('shade'):time,curve || 'ease-out');
                run(flyout,[{transform:id==='menu'?move(-150):'translateX(100%)'},{transform:'none'}],time,id==='menu'?'ease':curve || 'cubic-bezier(.2,.75,.25,1)');
                break;
            case 'marker': run(pin,[{opacity:.7,transform:'scale('+fade('pulse')+')'},{opacity:1,transform:'none'}]); break;
            case 'icons': run(plus,[{transform:'none'},{transform:'scale('+fade('press')+')'}],time,ease,{iterations:2,direction:'alternate'}); break;
            case 'wait': run(bar,[{opacity:0,transform:'scaleX(.1)'},{opacity:1,transform:'none'}],time,curve || 'ease-out',{delay:n('delay'),fill:'backwards'}); break;
            case 'diagram': run(picture,[{opacity:.78},{opacity:1}]); break;
            case 'photo': run(picture,[{opacity:fade('blend'),transform:move(n('shift'))},{opacity:1,transform:'none'}]); break;
            case 'open': run(tile,[{opacity:fade('openfade'),transform:move(n('offset'))},{opacity:1,transform:'none'}],time,curve || 'cubic-bezier(.18,.72,.24,1)'); break;
            case 'page':
            case 'confirm': run(tile,[{opacity:id==='page'?0:.72},{opacity:1}],time,curve || 'ease-out'); break;
            case 'slider': run(tile,[{transform:'translateX(150%)'},{transform:'none'}],time,'ease-out'); break;
            default: run(tile,[{opacity:fade('fade'),transform:move(n('rise'))},{opacity:1,transform:'none'}]);
        }
        q('#az-timing').textContent = reduced.matches ? 'Minskad rörelse är aktiverad' :
            (mobile ? 'Mobil' : 'Dator') + ' · ' + (time ? time+' ms' : 'Av') +
            (id==='wait' && time ? ' efter '+n('delay')+' ms' : '');
    }
    function preview(row) {
        if (row && samples[row.id]) sample.value = samples[row.id];
        if (row && ['desktop','mobile'].includes(row.id)) {
            preferredDevice = row.id;
            if (row.id === 'desktop' && sample.value === 'menu') sample.value = 'entry';
        }
        clearTimeout(timer);
        timer = setTimeout(() => play(),110);
    }
    reduced.addEventListener?.('change', () => play(false));
    sample.onchange = () => play();
    device.onchange = () => {
        preferredDevice = device.value;
        play();
    };
    q('#az-replay').onclick = () => play();
    for (const row of rows.values()) {
        const {el,slider,number,scale} = row;
        el.addEventListener('input', event => {
            if (event.target === number) {
                if (!number.validity.valid) return;
                slider.value = Math.round(number.valueAsNumber * scale);
            }
            sync();
            preview(row);
        });
        if (number) number.addEventListener('blur', () => { number.value = Number(slider.value)/scale; });
        el.querySelector('.az-reset').onclick = () => { restore(row); sync(); preview(row); };
    }
    for (const button of all('[data-group]')) {
        button.onclick = () => {
            for (const row of rows.values()) {
                if (row.group !== button.closest('section')) continue;
                if (button.dataset.group === 'default') restore(row);
                else row.check.checked = button.dataset.group === 'on';
            }
            sync();
            play();
        };
    }
    for (const button of presetButtons) {
        button.onclick = () => {
            const preset = presets[button.dataset.preset];
            for (const row of adjustable) {
                if (row.check.checked) row.slider.value = presetValue(row,preset);
            }
            sync();
            play();
        };
    }
    q('#az-discard').onclick = () => {
        for (const [id,row] of rows) restore(row,saved[id]);
        choose(active);
        sync();
        play(false);
    };

    // Portable settings contain only the known switches and integer values.
    const file = q('#az-file');
    const error = q('#az-error');
    q('#az-export').onclick = () => {
        const data = JSON.stringify({format:'azom-dk-motion/1',controls:values()},null,2);
        const url = URL.createObjectURL(new Blob([data],{type:'application/json'}));
        const link = document.createElement('a');
        link.href = url;
        link.download = 'azom-dk-rorelse-'+new Date().toISOString().slice(0,10)+'.json';
        link.click();
        setTimeout(() => URL.revokeObjectURL(url),2000);
    };
    q('#az-import').onclick = () => file.click();
    file.onchange = async () => {
        const upload = file.files[0];
        if (!upload) return;
        error.hidden = true;
        try {
            if (upload.size > 32768) throw Error();
            const data = JSON.parse(await upload.text());
            if (data.format !== 'azom-dk-motion/1' || Object.keys(data.controls).length !== rows.size) throw Error();
            for (const [id,row] of rows) {
                const entry = data.controls[id];
                if (typeof entry?.on !== 'boolean') throw Error();
                if (row.slider) {
                    const test = row.slider.cloneNode(true);
                    test.value = entry.value;
                    if (!Number.isInteger(entry.value) || test.value !== String(entry.value)) throw Error();
                }
            }
            for (const [id,row] of rows) restore(row,data.controls[id]);
            sync();
            changes.checked = dirty;
            search.value = '';
            filter();
            play(false);
            status.textContent = dirty ? 'Importerade värden · granska och spara' : 'Filen matchar sparade värden';
        } catch {
            error.textContent = 'Kunde inte läsa filen. Välj en oförändrad JSON-export från den här panelen.';
            error.hidden = false;
        } finally { file.value = ''; }
    };
    window.addEventListener('beforeunload',event => {
        if (dirty) { event.preventDefault(); event.returnValue = ''; }
    });
    form.addEventListener('submit', event => {
        const message = event.submitter?.dataset.confirm;
        if (message && !confirm(message)) { event.preventDefault(); return; }
        dirty = false;
    });
    window.addEventListener('pageshow',() => sync());
    filter();
    sync();
    play(false);
    panel.classList.add('ready');
})();
