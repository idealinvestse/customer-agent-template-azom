/* Aggregate actions only. No visitor IDs, query text, browser storage or external pixels. */
(() => {
    'use strict';
    const root = document.querySelector('#azig.ag-ready');
    const config = root?.querySelector('#azig-stats');
    if (!config) return;
    const { endpoint, period, ticket, products, feedback } = JSON.parse(config.textContent);
    if (new URL(endpoint, location.href).origin !== location.origin) return;
    const all = selector => [...root.querySelectorAll(selector)];
    const seen = new Set();
    const pending = new Map();
    const inflight = new Set();
    const searches = new Map();
    let allowed = false;
    let timer;
    function cookie(name) {
        const part = document.cookie.split(';').map(s => s.trim()).find(s => s.startsWith(name + '='));
        return part ? decodeURIComponent(part.slice(name.length + 1)) : null;
    }
    function consent() {
        try {
            if (navigator.globalPrivacyControl || navigator.doNotTrack === '1') return false;
            const yes = cookie('cookieyes-consent');
            return (yes === null || /(?:^|,)analytics:yes(?:,|$)/.test(yes)) &&
                cookie('wp_consent_statistics') === 'allow' && typeof window.wp_has_consent === 'function' &&
                window.wp_has_consent('statistics') === true;
        } catch { return false; }
    }
    async function send(events) {
        if (!allowed || !consent()) return false;
        const controller = new AbortController();
        inflight.add(controller);
        const expiry = setTimeout(() => controller.abort(), 9000);
        try {
            const response = await fetch(endpoint, {
                method: 'POST', credentials: 'same-origin', cache: 'no-store', keepalive: true,
                referrerPolicy: 'no-referrer', redirect: 'error', signal: controller.signal,
                headers: { 'Content-Type': 'application/json', 'X-Azom-Guide': '1' },
                body: JSON.stringify({ period, ticket, events }),
            });
            return response.status === 204;
        } catch { return false; }
        finally { clearTimeout(expiry); inflight.delete(controller); }
    }
    function flush() {
        clearTimeout(timer);
        if (!pending.size) return;
        const events = [...pending.values()];
        pending.clear();
        if (allowed && consent()) void send(events);
    }
    function count(type, value = '', once = true, selectionKey = '') {
        if (!allowed || !consent()) return;
        const key = type + ':' + value;
        const dedup = key + ':' + selectionKey;
        if (once && seen.has(dedup)) return;
        const event = [type, value];
        if (type === 'product') {
            if (!Object.hasOwn(products, value)) return;
            event.push(products[value]);
        }
        if (once) seen.add(dedup);
        if (pending.has(key) || pending.size >= 16) flush();
        pending.set(key, event);
        if (pending.size === 1) timer = setTimeout(flush, 950);
    }
    function selection() {
        if (!allowed) return;
        if (root.classList.contains('ag-wait')) count('stop');
        const { product: id, car } = root.dataset;
        if (id && Object.hasOwn(products, id)) count('product', id);
        if (car && Object.hasOwn(profiles, car)) count('car', car);
    }
    const profiles = JSON.parse(root.querySelector('#azig-data').textContent).biler;
    const buttons = [];
    function voteControl(row) {
        const vote = document.createElement('div');
        vote.className = 'ag-vote ag-interactive';
        vote.hidden = true;
        const label = document.createElement('span');
        label.textContent = 'Hjalp vejledningen dig?';
        label.setAttribute('role', 'status');
        vote.append(label);
        for (const [type, title] of [['yes', 'Ja'], ['no', 'Nej']]) {
            const button = document.createElement('button');
            button.type = 'button';
            button.textContent = title;
            button.addEventListener('click', async () => {
                if (!allowed || !consent()) return;
                const choices = [...vote.querySelectorAll('button')];
                choices.forEach(b => b.disabled = true);
                const ok = await send([[type, row.id.slice(6)]]);
                if (!allowed || !vote.isConnected || !consent()) return;
                if (ok) {
                    choices.forEach(b => b.remove());
                    label.textContent = type === 'yes' ? 'Tak for dit svar.' : 'Tak for dit svar. Har du stadig brug for hjælp?';
                    if (type === 'no') {
                        const link = document.createElement('a');
                        link.href = '#azig-support';
                        link.textContent = 'Kontakt AZOM';
                        vote.append(link);
                    }
                } else {
                    label.textContent = 'Svaret blev ikke gemt. Prøv igen senere.';
                    choices.forEach(b => b.disabled = false);
                }
            });
            vote.append(button);
        }
        row.querySelector('.ag-topic-actions').before(vote);
        buttons.push(vote);
    }
    function refresh() {
        const active = consent();
        if (active === allowed) return;
        allowed = active;
        if (!allowed) {
            clearTimeout(timer);
            pending.clear();
            searches.forEach(id => clearTimeout(id));
            searches.clear();
            inflight.forEach(c => c.abort());
            buttons.forEach(b => b.remove());
            buttons.length = 0;
            return;
        }
        if (feedback) all('.ag-topic').forEach(voteControl);
        buttons.forEach(b => b.hidden = false);
        count('view');
        selection();
        if (!root.classList.contains('ag-wait')) {
            all('.ag-topic[open]').filter(n => n.getClientRects().length).forEach(n => count('topic', n.id.slice(6)));
        }
    }
    for (const name of ['wp_listen_for_consent_change', 'cookieyes_consent_update', 'cookieyes_banner_load']) {
        document.addEventListener(name, () => { refresh(); setTimeout(refresh, 60); });
    }
    window.addEventListener('load', refresh);
    window.addEventListener('pageshow', refresh);
    window.addEventListener('pagehide', flush);
    document.addEventListener('visibilitychange', () => document.hidden ? flush() : refresh());
    root.addEventListener('azig:choice', selection);
    root.addEventListener('toggle', e => {
        if (e.target.matches('.ag-topic[open]') && e.target.getClientRects().length) count('topic', e.target.id.slice(6));
    }, true);
    for (const input of all('#azig-search,#azig-topic-search,#azig-filter-field')) {
        input.addEventListener('input', () => {
            clearTimeout(searches.get(input));
            if (!allowed || !consent() || input.value.trim().length < 2) return;
            const found = input.id === 'azig-search' ? !!root.querySelector('#azig-list [role=option]') :
                input.id === 'azig-topic-search' ? root.querySelector('.ag-no-topic').hidden :
                !!root.querySelector('#azig-items a');
            searches.set(input, setTimeout(() => count(found ? 'search' : 'miss', '', false), 950));
        });
    }
    root.addEventListener('click', e => {
        if (!allowed) return;
        const el = e.target.closest('a,button');
        if (!el) return;
        if (el.dataset.device) count('device', el.dataset.device);
        if (el.matches('.ag-share,.ag-topic-share')) count('share', '', false);
        if (el.matches('.ag-print,.ag-topic-print')) count('print', '', false);
        if (el.matches('[data-picture],.ag-enlarge,[aria-haspopup=dialog]')) count('zoom', '', false);
        if (el.matches('.ag-support a,.ag-copy-help,#azig-stop,.ag-vote a,.ag-empty a:not([href^="#"])')) count('contact', '', false);
        if (el.matches('a[href]')) {
            const path = new URL(el.href).pathname;
            const file = path.match(/\/azom-(standard-2|standard|plus|xbo|tjekliste)\.pdf$/);
            if (file || el.id === 'azig-manual') count('pdf', file?.[1] || 'product', false);
        }
    });
    root.addEventListener('change', e => {
        if (!allowed || !e.target.matches('.ag-step input:checked')) return;
        const plan = e.target.closest('[data-plan]');
        const choice = root.dataset.car + '/' + root.dataset.product;
        count('start', plan.dataset.plan, true, choice);
        if (!plan.querySelector('input[type=checkbox]:not(:checked)')) count('complete', plan.dataset.plan, true, choice);
    });
    refresh();
})();
