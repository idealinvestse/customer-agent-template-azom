(() => {
    'use strict';
    const root = document.querySelector('.mk[data-status-nonce]');
    if (!root) return;

    root.querySelector('[data-configure]')?.addEventListener('click', event => {
        const editor = root.querySelector('#mk-editor');
        if (!editor) return;
        event.preventDefault();
        editor.open = true;
        editor.querySelector('[name="configuration"]')?.focus();
    });

    const bulk = root.querySelector('.mk-bulk');
    if (bulk) {
        const all = bulk.querySelector('[data-all]');
        const boxes = [...bulk.querySelectorAll('[data-row]')];
        const mode = bulk.querySelector('[name="mode"]');
        const groupSeries = bulk.querySelector('[name="group_series"]');
        const fitCheck = bulk.querySelector('[name="fit_checked"]');
        const estimate = bulk.querySelector('[data-batch-cost]');
        const maximum = Number(estimate.dataset.batchCapacity);
        const counter = bulk.querySelector('[data-selection]');
        const sync = () => {
            for (const box of boxes) {
                const eligible = mode.value === 'compare' ? true : mode.value === 'save' ? box.dataset.saved !== '1' :
                    mode.value === 'drop' ? box.dataset.saved === '1' :
                    box.dataset.eligible === '1' && (mode.value !== 'series' || box.dataset.mapped !== '1');
                box.disabled = !eligible;
                if (!eligible) box.checked = false;
                box.closest('tr').classList.toggle('mk-selected', box.checked);
            }
            const rows = boxes.filter(box => !box.disabled);
            const count = rows.filter(el => el.checked).length;
            all.disabled = !rows.length || (mode.value === 'compare' && rows.length > 4 && !count);
            all.checked = count > 0 && count === rows.length;
            all.indeterminate = count > 0 && count < rows.length;
            counter.textContent = count ? count + ' markerade' : 'Markera sidan';
            groupSeries.closest('label').hidden = mode.value !== 'series';
            groupSeries.required = mode.value === 'series';
            groupSeries.disabled = mode.value !== 'series';
            if (fitCheck) {
                fitCheck.closest('label').hidden = mode.value !== 'refine';
                fitCheck.required = mode.value === 'refine';
                fitCheck.disabled = mode.value !== 'refine';
            }
            let message = {
                template: 'Mallutkast använder inga AI-anrop.',
                compare: 'Välj två till fyra källsidor. Jämför årsmodell, källkategori och tekniska uppgifter.',
                refine: 'Uppdaterar bara avläst märke, modell och år för markerade källor.',
                park: 'Parkerade produkter undantas från automatiken.',
                save: 'Spara för senare. Bara du ser din lista.',
                drop: 'Produkterna finns kvar i katalogen.',
                series: 'Ange bara en serie som du har verifierat för alla valda produkter. Tidigare val bevaras.'
            }[mode.value];
            const over = mode.value === 'ai' && count > maximum;
            if (mode.value === 'ai') {
                const parts = [];
                if (estimate.dataset.batchText === '1') parts.push(count + ' textjobb');
                if (estimate.dataset.batchImage === '1') parts.push(count + ' bildförsök via Codex');
                const total = Number(estimate.dataset.batchCost) * count / 1000000;
                if (total) parts.push('högst ' + total.toLocaleString('sv-SE', {maximumFractionDigits: 6}) + ' USD för API');
                message = (parts.length ? parts.join(' · ') + '. ' : '') +
                    (over ? 'Minska urvalet. ' : '') + 'Uppskattat utrymme just nu är ' + maximum + ' nya utkast.';
            }
            estimate.textContent = message;
            estimate.classList.toggle('mk-attention', over);
            bulk.querySelector('button').disabled = count === 0 || over || (mode.value === 'compare' && (count < 2 || count > 4));
        };
        bulk.addEventListener('change', event => {
            if (fitCheck && event.target !== fitCheck) fitCheck.checked = false;
        });
        all.addEventListener('change', () => {
            const clearComparison = mode.value === 'compare' && boxes.filter(box => !box.disabled).length > 4;
            for (const box of boxes) if (!box.disabled) box.checked = !clearComparison && all.checked;
            sync();
        });
        boxes.forEach(box => box.addEventListener('change', sync));
        mode.addEventListener('change', sync);
        window.addEventListener('pageshow', sync);
        sync();
    }

    const dirty = new Set();
    // Keep the short-lived user code in this tab only. Poll with the opaque flow ID.
    const bindCodex = (panel, settings, resetPermission) => {
        const find = name => panel.querySelector('[data-device-' + name + ']');
        const notice = find('message');
        const fields = settings.elements;
        const start = panel.querySelector('[data-device="start"]');
        const handoff = panel.querySelector('#mk-device-box');
        const buttons = panel.querySelectorAll('[data-device]');
        let flow = '';
        let expires = 0;
        let ticker, timer, controller;
        const show = (message, failed = false) => {
            notice.className = failed ? 'mk-note mk-warning' : 'mk-note mk-info';
            notice.textContent = message;
        };
        const clear = () => {
            flow = '';
            find('code').textContent = '';
            find('time').textContent = '';
            handoff.hidden = true;
            clearInterval(ticker);
            clearTimeout(timer);
        };
        const status = (state, text) => {
            panel.dataset.state = state;
            find('status').textContent = text;
            find('login').hidden = state === 'connected' || !!flow;
            find('account').hidden = state !== 'connected';
            start.textContent = state === 'pending' ? 'Skapa en ny kod' : 'Anslut med Codex';
        };
        const fail = message => {
            clear();
            if (panel.dataset.state === 'pending') status('pending', 'Kontrollera anslutningen');
            show(message, true);
        };
        const tick = () => {
            const left = Math.ceil((expires - Date.now()) / 1000);
            if (left <= 0) {
                controller?.abort();
                controller = null;
                buttons.forEach(button => button.disabled = false);
                clear();
                status('disconnected', 'Koden har gått ut');
                show('Skapa en ny kod om du fortfarande vill ansluta. Om du redan godkänt inloggningen kan du ladda om sidan för att kontrollera den.', true);
                return;
            }
            find('time').textContent = Math.floor(left / 60) + ' min ' + left % 60 + ' s';
        };
        const updateAccount = data => {
            const connected = data.state === 'connected';
            if (connected && (!/^[a-f0-9]{32}$/.test(data.profile) || !data.models || typeof data.models !== 'object')) throw new Error();
            const models = connected ? Object.entries(data.models) : [];
            const select = fields.codex_model;
            const same = connected && data.profile === fields.codex_profile.value;
            const model = same ? select.value : '';
            select.replaceChildren(new Option('Välj modell', ''));
            for (const [value, label] of models) select.add(new Option(label, value));
            select.value = models.some(([value]) => value === model) ? model : '';
            fields.codex_profile.value = connected ? data.profile : '';
            const usesCodex = fields.text_auth.value === 'codex'
                || (fields.image_auth.value === 'codex' && fields.generate.checked);
            if (usesCodex && (!same || !select.value)) resetPermission(true);
            else if (data.aiDisabled === true) resetPermission();
            if (data.aiDisabled === true) {
                if (data.snapshot && data.nonce && fields.snapshot.value === data.previousSnapshot) {
                    fields.snapshot.value = data.snapshot;
                    fields.azmk_nonce.value = data.nonce;
                }
            }
            settings.querySelector('[data-device-models]').hidden = !connected;
            settings.querySelector('[data-device-missing]').hidden = connected;
            find('label').textContent = connected ? data.label : '';
            find('image-blocked').hidden = !connected || data.imageBlocked !== true;
            find('choose').hidden = !models.length;
            find('advice').textContent = models.length ? 'Välj modell och ange dina gränser. Du aktiverar nya huvudbilder separat.'
                : 'Inga modeller är tillgängliga. Prova att uppdatera modellistan.';
            status(data.state, connected ? 'Ansluten' : data.state === 'reauth' ? 'Logga in igen' : 'Inte ansluten');
        };
        const request = async op => {
            if ((controller && op !== 'cancel') || (['poll', 'cancel'].includes(op) && !flow)) return;
            if (op === 'disconnect' && !window.confirm('Koppla från Codex och stoppa nya jobb som använder kontot?')) return;
            clearTimeout(timer);
            controller?.abort();
            const current = controller = new AbortController();
            const timeout = window.setTimeout(() => current.abort(), 25000);
            const body = new URLSearchParams({action: 'azmk_codex', nonce: panel.dataset.codex, op});
            if (op === 'poll' || op === 'cancel') body.set('flow', flow);
            if (op === 'disconnect' || op === 'refresh') body.set('profile', fields.codex_profile.value);
            if (op === 'cancel') clear();
            if (op !== 'poll') {
                buttons.forEach(button => button.disabled = true);
                show(op === 'start' ? 'Hämtar en engångskod från OpenAI…' : 'Uppdaterar anslutningen…');
            }
            try {
                if (!window.ajaxurl) throw new Error();
                const url = new URL(window.ajaxurl, window.location.href);
                if (url.origin !== window.location.origin) throw new Error();
                const response = await fetch(url.href, {
                    method: 'POST', credentials: 'same-origin', cache: 'no-store', redirect: 'error', body, signal: current.signal
                });
                const result = await response.json();
                if (current !== controller) return;
                const data = result.data;
                if (!response.ok || !result.success) {
                    fail(data?.message || 'Kunde inte kontrollera Codex. Ladda om sidan för att se anslutningen.');
                    return;
                }
                if (data.state === 'pending') {
                    if (op === 'start') {
                        if (typeof data.flow !== 'string' || !/^[a-f0-9]{32}$/.test(data.flow)
                            || typeof data.code !== 'string' || !/^[A-Za-z0-9-]{4,32}$/.test(data.code)
                            || data.url !== 'https://auth.openai.com/codex/device' || data.url !== find('link').href
                            || !Number.isInteger(data.ttl) || data.ttl < 1 || data.ttl > 900) throw new Error();
                        flow = data.flow;
                        find('code').textContent = data.code;
                        expires = Date.now() + data.ttl * 1000;
                        tick();
                        ticker = window.setInterval(tick, 1000);
                        status('pending', 'Väntar på inloggning');
                        handoff.hidden = false;
                        find('copy').focus();
                        show('När du har godkänt inloggningen uppdateras den här sidan automatiskt.');
                    } else if (op !== 'poll') throw new Error();
                    if (!document.hidden) timer = window.setTimeout(() => request('poll'), 3500);
                    return;
                }
                if (!['connected', 'disconnected', 'reauth'].includes(data.state)) throw new Error();
                clear();
                updateAccount(data);
                if (data.state === 'connected') {
                    show(op === 'refresh' ? 'Modellistan har uppdaterats.' : 'Du är inloggad. Inloggningen har inte startat några AI-jobb.');
                } else if (op === 'cancel' || op === 'disconnect') {
                    show(op === 'cancel' ? 'Inloggningen har avbrutits.' : 'Codex är frånkopplat.');
                } else show('Du behöver logga in igen. Skapa en ny engångskod.', true);
            } catch {
                if (current === controller) fail('Kunde inte bekräfta anslutningen. Ladda om sidan för att kontrollera vad som hände.');
            } finally {
                clearTimeout(timeout);
                if (current === controller) {
                    controller = null;
                    buttons.forEach(button => button.disabled = false);
                }
            }
        };
        buttons.forEach(button => button.addEventListener('click', () => request(button.dataset.device)));
        find('choose').addEventListener('click', () => {
            if (fields.text_auth.value !== 'codex' || fields.image_auth.value !== 'codex') {
                fields.text_auth.value = 'codex';
                fields.image_auth.value = 'codex';
                resetPermission(true);
                dirty.add(settings);
            }
            fields.codex_model.focus();
        });
        find('copy').addEventListener('click', async () => {
            if (!flow) return;
            const active = flow;
            try {
                await navigator.clipboard.writeText(find('code').textContent);
                if (active === flow) show('Koden är kopierad. Klistra in den hos OpenAI.');
            } catch {
                if (active === flow) show('Markera och kopiera engångskoden manuellt.', true);
            }
        });
        document.addEventListener('visibilitychange', () => {
            clearTimeout(timer);
            if (!document.hidden && flow) {
                tick();
                if (flow) request('poll');
            }
        });
        window.addEventListener('pagehide', () => {
            const interrupted = !!controller;
            controller?.abort();
            controller = null;
            clear();
            buttons.forEach(button => button.disabled = false);
            if (panel.dataset.state === 'pending') {
                status('pending', 'Kontrollera anslutningen');
                show('Ladda om sidan för att se anslutningen eller skapa en ny kod.', true);
            } else if (interrupted) {
                show('Ladda om sidan för att kontrollera anslutningen.', true);
            }
        });
    };
    const connect = root.querySelector('[data-connect]');
    if (connect) {
        const settings = root.querySelector('.mk-settings');
        const fields = settings.elements;
        const auth = fields.text_auth;
        const image = fields.image_auth;
        const profile = fields.chat_profile;
        const permissionNote = settings.querySelector('[data-permission-change]');
        let pickedImage = fields.ai.defaultChecked && fields.generate.defaultChecked;
        const switchPanel = () => {
            const codexImage = image.value === 'codex';
            const generate = fields.generate.checked;
            const enabled = fields.ai.checked;
            const conditions = {
                codex: auth.value === 'codex' || codexImage,
                api: auth.value === 'api' || (generate && !codexImage),
                originals: !generate,
                'plan-text': auth.value !== 'api',
                'only-image': codexImage && auth.value !== 'codex',
                'image-api': !codexImage && generate,
                'image-codex': codexImage,
            };
            for (const section of settings.querySelectorAll('[data-when]')) {
                section.hidden = !conditions[section.dataset.when];
            }
            for (const section of settings.querySelectorAll('[data-auth-panel]')) {
                section.hidden = section.dataset.authPanel !== auth.value;
            }
            for (const section of settings.querySelectorAll('[data-chat-model]')) {
                section.hidden = section.dataset.chatModel !== profile?.value;
            }
            // An abandoned API key or deletion must not be posted after switching services.
            for (const control of settings.querySelectorAll('input[type="password"], [name="forget_image"], [name="forget_text"]')) {
                control.disabled = !!control.closest('[hidden]');
            }
            fields.per_day.min = enabled ? '1' : '0';
            fields.chat_limit.min = enabled && conditions['plan-text'] ? '1' : '0';
            for (const cap of [fields.codex_image_day, fields.codex_image_limit]) {
                if (cap) cap.min = enabled && generate && codexImage ? '1' : '0';
            }
            // Hidden caps still need to submit their saved values. Don't strand an invalid input
            // in a closed group when someone changes their mind before saving.
            if (!conditions.api) fields.limit.value = fields.limit.defaultValue;
            for (const cap of [fields.codex_image_day, fields.codex_image_limit, fields.chat_limit]) {
                if (cap?.closest('[hidden]') && !cap.validity.valid) cap.value = cap.defaultValue;
            }
        };
        const resetPermission = (resetImages = false) => {
            if (fields.ai.checked || fields.auto.checked) permissionNote.hidden = false;
            fields.ai.checked = false;
            fields.auto.checked = false;
            if (resetImages) fields.generate.checked = false;
            switchPanel();
        };
        auth.addEventListener('change', () => {
            if (!pickedImage && auth.value === 'codex' && fields.codex_model) image.value = 'codex';
            resetPermission(true);
        });
        image.addEventListener('change', () => {
            pickedImage = true;
            resetPermission(true);
        });
        fields.generate.addEventListener('change', () => resetPermission());
        fields.ai.addEventListener('change', () => {
            if (fields.ai.checked) permissionNote.hidden = true;
            else fields.auto.checked = false;
            switchPanel();
        });
        profile?.addEventListener('change', () => resetPermission(true));
        fields.codex_model?.addEventListener('change', () => resetPermission());
        const codex = connect.querySelector('[data-codex]');
        if (codex && codex.dataset.state !== 'offline') bindCodex(codex, settings, resetPermission);
        for (const select of settings.querySelectorAll('[data-chat-model] select')) {
            select.addEventListener('change', () => resetPermission(true));
        }
        switchPanel();
        const msg = connect.querySelector('[data-pair-message]');
        const box = connect.querySelector('[data-pair-box]');
        const code = connect.querySelector('[data-pair-code]');
        const codeBox = connect.querySelector('[data-code-box]');
        const confirm = connect.querySelector('[data-pair="confirm"]');
        const buttons = [...connect.querySelectorAll('[data-pair]')];
        let busy = false;
        let timer = 0;
        let review = '';
        let attempt = '';
        const showMessage = (message, failed = false) => {
            msg.className = failed ? 'mk-note mk-warning' : 'mk-note mk-info';
            msg.textContent = message;
        };
        const clearTicket = () => {
            code.textContent = '';
            codeBox.hidden = true;
        };
        const request = async (step, account = '') => {
            if (busy || !msg || !window.ajaxurl) return;
            if (['begin', 'reload', 'disconnect', 'confirm'].includes(step) && dirty.has(settings)
                && !window.confirm('Du har osparade inställningar. Vill du fortsätta även om de försvinner när sidan laddas om?')) return;
            if (step === 'disconnect' && !window.confirm('Koppla från kontot och stoppa nya jobb som använder det?')) return;
            if (step === 'begin' && !box.hidden) {
                showMessage('Slutför eller avbryt först den pågående inloggningen.', true);
                return;
            }
            busy = true;
            clearTimeout(timer);
            buttons.forEach(b => b.disabled = true);
            try {
                const body = new URLSearchParams({action: 'azmk_connect', nonce: connect.dataset.connect, step, account, review, attempt});
                const response = await fetch(window.ajaxurl, {
                    method: 'POST', credentials: 'same-origin', cache: 'no-store', body, redirect: 'error'
                });
                const result = await response.json();
                if (!result.success || !response.ok) {
                    clearTicket();
                    box.hidden = true;
                    showMessage(result.data?.message || 'Kunde inte verifiera kontot. Ladda om sidan.', true);
                    return;
                }
                const data = result.data;
                attempt = data.attempt || '';
                if (data.stage === 'empty') {
                    if (!box.hidden) showMessage('Koden är inte längre aktiv. Kontrollera åtkomsten i ChatGPT om du redan har loggat in.', true);
                    clearTicket();
                    box.hidden = true;
                    return;
                }
                if (['connected', 'disconnected', 'updated'].includes(data.stage)) {
                    dirty.clear();
                    if (data.revoked === false) {
                        window.alert('Lokalt utloggad. Kontrollera även att appens åtkomst är borttagen i ChatGPT.');
                    }
                    const back = new URL(window.location.href);
                    back.searchParams.delete('notice_id');
                    if (data.profile) back.searchParams.set('connected', data.profile);
                    else back.searchParams.delete('connected');
                    back.hash = 'mk-chatgpt';
                    if (back.search === window.location.search) window.location.reload();
                    else window.location.assign(back.href);
                    return;
                }
                if (data.stage !== 'new') clearTicket();
                if (data.stage === 'cancelled') {
                    box.hidden = true;
                    showMessage(data.revoked ? 'Anslutningen har avbrutits.' : 'Avbruten. Kontrollera även åtkomsten i ChatGPT.', !data.revoked);
                    return;
                }
                box.hidden = false;
                confirm.hidden = data.stage !== 'ready';
                review = data.review || '';
                if (data.stage === 'new') {
                    if (data.ticket) {
                        code.textContent = data.ticket;
                        codeBox.hidden = false;
                    }
                    showMessage(code.textContent ? 'Väntar på inloggningshjälpen.' : 'En kod finns redan. Slutför inloggningen eller välj Avbryt för att få en ny.');
                } else if (data.stage === 'claimed') {
                    showMessage('Hjälpen är ansluten. Slutför inloggningen hos OpenAI.');
                } else if (data.stage === 'ready') {
                    showMessage('Kontrollera att det är ditt konto innan du bekräftar. ' + data.label + ' · ' + data.count + (data.count === 1 ? ' modell.' : ' modeller.'));
                    confirm.focus();
                    return;
                }
                if (!document.hidden) timer = window.setTimeout(() => request('progress'), 4500);
            } catch {
                clearTicket();
                showMessage('Kontakten med WordPress bröts. Ladda om sidan för att kontrollera anslutningen.', true);
            } finally {
                busy = false;
                buttons.forEach(b => b.disabled = false);
            }
        };
        buttons.forEach(button => button.addEventListener('click', () => request(button.dataset.pair, button.dataset.account)));
        connect.querySelector('[data-copy-ticket]')?.addEventListener('click', async () => {
            if (!code.textContent) return;
            try {
                await navigator.clipboard.writeText(code.textContent);
                showMessage('Kod kopierad. Klistra in den i AZOM ChatGPT.');
            } catch {
                showMessage('Markera och kopiera engångskoden manuellt.', true);
            }
        });
        document.addEventListener('visibilitychange', () => {
            if (!box) return;
            clearTimeout(timer);
            if (!document.hidden && !box.hidden && confirm.hidden) request('progress');
        });
        window.addEventListener('pagehide', () => {
            clearTimeout(timer);
            if (code) clearTicket();
        });
        const helper = connect.querySelector('#mk-helper');
        if (helper && !helper.open) {
            connect.querySelector('summary').addEventListener('click', () => request('progress'), {once: true});
            settings.querySelector('a[href="#mk-helper"]')?.addEventListener('click', () => {
                helper.open = true;
                if (box?.hidden) request('progress');
            });
        } else if (msg) request('progress');
    }
    // Keep unsaved values in this tab on a validation error. Never persist inputs in browser storage.
    const submitForm = async (form, button) => {
        const fields = new FormData(form);
        fields.set('azmk_interactive', '1');
        let message = 'Kunde inte verifiera resultatet. Kontrollera vad som har sparats innan du försöker igen.';
        try {
            // WordPress posts a hidden input named "action", shadowing the form.action property.
            const target = new URL(form.getAttribute('action'), window.location.href);
            if (target.origin !== window.location.origin) throw new Error();
            const response = await fetch(target.href, {
                method: 'POST', credentials: 'same-origin', body: fields, cache: 'no-store', redirect: 'error'
            });
            const result = await response.json();
            if (response.ok && result.success && result.data?.url) {
                const url = new URL(result.data.url);
                if (url.origin !== window.location.origin) throw new Error();
                dirty.clear();
                window.location.assign(url.href);
                return;
            }
            if (result.data?.message) message = result.data.message;
        } catch { /* Never replay a save when the result is uncertain. */ }
        dirty.add(form);
        delete form.dataset.busy;
        form.removeAttribute('aria-busy');
        if (button) {
            button.disabled = false;
            button.textContent = button.dataset.label;
            delete button.dataset.label;
        }
        for (const check of form.querySelectorAll('[name="consent"], [name="replace_conflicts"]')) check.checked = false;
        for (const secret of form.querySelectorAll('input[type="password"]')) {
            if (secret.value) message += ' Ange nyckeln på nytt innan du sparar.';
            secret.value = '';
        }
        let error = form.querySelector('[data-edit-error]');
        if (!error) {
            error = document.createElement('div');
            error.className = 'mk-note mk-error';
            error.dataset.editError = '1';
            error.tabIndex = -1;
            error.setAttribute('role', 'alert');
            form.prepend(error);
        }
        error.textContent = message;
        error.focus();
    };
    root.querySelectorAll('.mk-track').forEach(form => {
        form.addEventListener('mk:editor-clean', () => dirty.delete(form));
        const status = form.querySelector('[data-cover-status]');
        const saved = status?.textContent;
        form.addEventListener('input', () => {
            if (status && form.querySelector('input[name="attachment"]:checked')?.defaultChecked) {
                status.textContent = saved;
                dirty.delete(form);
                return;
            }
            if (status) status.textContent = 'Osparat bildval. Klicka på Använd vald huvudbild för att spara.';
            dirty.add(form);
        });
    });
    window.addEventListener('beforeunload', event => {
        if (dirty.size) {
            event.preventDefault();
            event.returnValue = '';
        }
    });
    root.querySelectorAll('.mk-form').forEach(form => {
        form.addEventListener('submit', event => {
            if (form.dataset.busy) { event.preventDefault(); return; }
            if (form.querySelector('[name="op"]')?.value === 'export') return;
            if (form.querySelector('[name="op"]')?.value === 'publish' && dirty.size) {
                event.preventDefault();
                window.alert('Du har osparade ändringar. Spara eller återställ dem innan du publicerar.');
                const first = dirty.values().next().value;
                const group = first.closest('details');
                if (group) group.open = true;
                first.querySelector('button')?.focus();
                return;
            }
            if ([...dirty].some(other => other !== form)
                && !window.confirm('Du har osparade ändringar i ett annat formulär. Vill du lämna dem och fortsätta?')) {
                event.preventDefault();
                return;
            }
            const edit = ['edit', 'mapping', 'settings', 'commercial', 'price_preview'].includes(
                form.querySelector('[name="op"]')?.value
            ) && typeof fetch === 'function';
            if (edit) event.preventDefault();
            else dirty.clear();
            form.dataset.busy = '1';
            form.setAttribute('aria-busy', 'true');
            if (event.submitter) {
                event.submitter.dataset.label = event.submitter.textContent;
                event.submitter.disabled = true;
                event.submitter.textContent = 'Arbetar…';
            }
            if (edit) submitForm(form, event.submitter);
        });
    });
    window.addEventListener('pageshow', () => {
        for (const form of root.querySelectorAll('[data-busy]')) {
            delete form.dataset.busy;
            form.removeAttribute('aria-busy');
            const button = form.querySelector('[data-label]');
            if (button) {
                button.textContent = button.dataset.label;
                delete button.dataset.label;
                button.disabled = false;
            }
        }
    });

    // Never refresh the entire page: someone may be editing copy or a price.
    if (root.dataset.refresh !== '1' || !window.ajaxurl) return;
    const item = root.querySelector('[data-mk-item]');
    let timer;
    let done = false;
    const update = async () => {
        if (document.hidden || done) return;
        try {
            const body = new URLSearchParams({action: 'azmk_status', nonce: root.dataset.statusNonce});
            if (item) body.set('item', item.dataset.mkItem);
            const response = await fetch(window.ajaxurl, {method: 'POST', credentials: 'same-origin', body, cache: 'no-store'});
            if (!response.ok) throw new Error();
            const payload = await response.json();
            if (!payload.success) throw new Error();
            const {scan, queue, paused} = payload.data;
            for (const el of root.querySelectorAll('[data-mk]')) {
                const [key, stat] = el.dataset.mk.split('.');
                const n = payload.data[key]?.[stat];
                if (Number.isSafeInteger(n)) el.textContent = n.toLocaleString('sv-SE');
            }
            for (const el of root.querySelectorAll('[data-scan]')) {
                el.max = Math.max(1, scan.indexes + scan.products);
                el.value = scan.completed + scan.errors;
            }
            done = paused || !queue.waiting && !queue.running;
            const progress = payload.data.item;
            if (item && progress) {
                const label = item.querySelector('[data-step]');
                const detail = item.querySelector('[data-step-detail]');
                if (progress.queued) {
                    if (label.textContent !== progress.label) label.textContent = progress.label;
                    const count = progress.photos + ' av ' + progress.total + ' originalfoton har sparats.';
                    if (count !== detail.textContent) detail.textContent = count;
                } else {
                    done = true;
                    label.textContent = progress.label;
                    detail.textContent = 'Bearbetningen av den här produkten har avslutats.';
                    const link = item.querySelector('[data-step-link]');
                    link.textContent = progress.draft ? 'Granska utkast' : 'Visa resultat';
                    link.classList.replace('mk-secondary', 'mk-primary');
                    item.querySelector('form')?.remove();
                }
            }
            if ((done && !item) || paused) {
                const note = document.createElement('div');
                note.className = 'mk-info';
                note.setAttribute('role', 'status');
                note.textContent = paused ? 'Kön har pausats.' : 'Kön har bearbetats. Uppdatera för att se aktuella produkter och eventuella fel.';
                const link = document.createElement('a');
                link.href = window.location.href;
                link.textContent = 'Uppdatera vyn';
                note.append(link);
                root.querySelector('.mk-main').prepend(note);
            }
        } catch {
            root.querySelector('[data-mk-live]').textContent = 'Kunde inte uppdatera status. Ladda om sidan för att kontrollera kön.';
        } finally {
            if (!done && !document.hidden) timer = window.setTimeout(update, 15000);
        }
    };
    document.addEventListener('visibilitychange', () => {
        clearTimeout(timer);
        if (!document.hidden && !done) timer = window.setTimeout(update, 1000);
    });
    timer = window.setTimeout(update, 12000);
})();
