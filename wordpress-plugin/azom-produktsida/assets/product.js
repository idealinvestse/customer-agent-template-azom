(() => {
    'use strict';
    const root = document.querySelector('#azp-product');
    if (!root || root.dataset.preview === '1') return;
    const one = (selector, node = root) => node.querySelector(selector);
    const all = (selector, node = root) => [...node.querySelectorAll(selector)];
    const nb = root.lang === 'nb';
    const version = document.currentScript?.src ? new URL(document.currentScript.src).search : '';
    async function showTerms(sheet) {
        const status = one('.azp-terms-status',sheet);
        if (sheet.dataset.loading || !status || status.hidden) return;
        sheet.dataset.loading = '1';
        status.textContent = 'Henter vilkår…';
        try {
            const module = await import('./terms.js' + version);
            const body = await module.answers(one('.azp-sheet-link',sheet).href,root.lang);
            one('.azp-terms-answers',sheet).replaceWith(body);
            status.hidden = true;
        } catch {
            status.textContent = nb ? 'Åpne butikkens vilkår for å lese om frakt og retur.' :
                'Åbn butikkens handelsbetingelser for at læse om fragt og retur.';
        } finally { delete sheet.dataset.loading; }
    }
    const header = document.querySelector('body.single-product .nav02');
    if (header) {
        const measure = () => {
            const h = Math.ceil(header.getBoundingClientRect().bottom);
            if (h > 0 && h < innerHeight * 0.6) {
                document.documentElement.style.setProperty('--azp-nav', h + 'px');
            }
        };
        measure();
        if (window.ResizeObserver) new ResizeObserver(measure).observe(header);
        window.addEventListener('resize', measure, {passive: true});
    }
    const main = one('.azp-main-img');
    const mobileSource = one('.azp-responsive source');
    const firstMedia = mobileSource?.media;
    if (mobileSource) {
        // A cached product page may outlive a WebP copy. Retry with the normal WordPress set once.
        const fallback = () => {
            if (main.currentSrc.includes('/azom-produktsida/') && mobileSource.isConnected) mobileSource.remove();
        };
        main.addEventListener('error',fallback);
        if (main.complete && !main.naturalWidth) fallback();
    }
    const images = all('.azp-thumbs a');
    const zoom = one('.azp-zoom');
    const dialog = one('.azp-dialog');
    const counter = one('.azp-count');
    const stage = one('.azp-photo');
    const thumbs = one('.azp-thumbs');
    const galleryToggle = one('.azp-gallery-toggle');
    const canvas = one('.azp-canvas');
    let index = 0;
    let scale = 1;
    let refreshViewer;
    function enlarge() {
        const image = one('img', dialog);
        image.src = zoom.href;
        image.alt = main.alt;
        refreshViewer?.();
    }
    function revealThumb(option, rail = thumbs) {
        if (!option || rail.hidden || !rail.clientWidth) return;
        const box = rail.getBoundingClientRect();
        const tile = option.getBoundingClientRect();
        if (tile.left < box.left || tile.right > box.right) rail.scrollLeft += tile.left - box.left - 4;
        if (tile.top < box.top || tile.bottom > box.bottom) rail.scrollTop += tile.top - box.top - 4;
    }
    galleryToggle?.addEventListener('click', () => {
        const expand = galleryToggle.getAttribute('aria-expanded')!=='true';
        galleryToggle.setAttribute('aria-expanded',String(expand));
        if (expand) revealThumb(images[index]);
    });
    function choose(next, focus = false) {
        if (!images.length) return;
        index = (next + images.length) % images.length;
        const option = images[index];
        if (mobileSource && mobileSource.isConnected) mobileSource.media=index===0?firstMedia:'not all';
        images.forEach((element, i) => element.setAttribute('aria-current', String(index === i)));
        if (option.dataset.srcset) main.srcset = option.dataset.srcset;
        else main.removeAttribute('srcset');
        main.src = option.dataset.photo;
        main.alt = option.dataset.alt;
        if (zoom) zoom.href = option.href;
        if (dialog?.open) enlarge();
        if (focus) option.focus({preventScroll:true});
        counter.textContent = (index + 1) + ' / ' + images.length;
        if (galleryToggle) one('span',galleryToggle).textContent = counter.textContent;
        revealThumb(option);
    }
    images.forEach((element, i) => element.addEventListener('click', event => {
        if (event.ctrlKey || event.metaKey || event.shiftKey) return;
        event.preventDefault();
        choose(i);
    }));
    all('[data-turn]').forEach(button => button.addEventListener('click', () => choose(index + Number(button.dataset.turn))));
    one('.azp-gallery').addEventListener('keydown', event => {
        if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey ||
            !['ArrowLeft','ArrowRight'].includes(event.key)) return;
        event.preventDefault();
        choose(index + (event.key === 'ArrowRight' ? 1 : -1), images.includes(event.target));
        if (event.target.closest('.azp-filmstrip')) one('.azp-filmstrip [aria-current=true]').focus({preventScroll:true});
    });
    let swipedUntil = 0;
    for (const surface of [stage,canvas || dialog].filter(Boolean)) {
        let start;
        surface.addEventListener('touchstart', event => {
            start = event.touches.length === 1 && (surface===stage || scale===1) ? event.touches[0] : null;
        }, {passive:true});
        surface.addEventListener('touchcancel', () => {start=null;}, {passive:true});
        surface.addEventListener('touchend', event => {
            if (!start || event.touches.length) return;
            const dx = event.changedTouches[0].clientX - start.clientX;
            const dy = event.changedTouches[0].clientY - start.clientY;
            start = null;
            if (Math.abs(dx) > 48 && Math.abs(dx) > 1.6 * Math.abs(dy) &&
                (window.visualViewport?.scale || 1) <= 1) {
                swipedUntil = Date.now() + 350;
                choose(index + (dx > 0 ? -1 : 1));
            }
        }, {passive:true});
    }
    if (zoom && dialog?.showModal) {
        let galleryPosition;
        if (canvas) {
            const image = one('img',canvas);
            const strip = one('.azp-filmstrip',dialog);
            const help = one('#azp-view-help',dialog);
            const prompt = help.textContent;
            const levels = all('[data-scale]',dialog);
            // Keep the entire photo reachable using native scrolling, including the top-left at 3×.
            function resize(next, x, y) {
                if (!dialog.open) return;
                const centreX = x ?? ((canvas.clientWidth/2 + canvas.scrollLeft) / (canvas.scrollWidth || 1));
                const centreY = y ?? ((canvas.clientHeight/2 + canvas.scrollTop) / (canvas.scrollHeight || 1));
                scale = Math.max(1,Math.min(next,3));
                canvas.classList.toggle('is-zoomed',scale>1);
                levels.forEach(b => b.setAttribute('aria-pressed',String(Number(b.dataset.scale)===scale)));
                help.textContent = scale>1 ? help.dataset.move : prompt;
                const width = canvas.clientWidth, height = canvas.clientHeight;
                if (!image.complete || !image.naturalWidth || !width || !height) {
                    image.style.width = image.style.height = '';
                    return;
                }
                const fit = Math.min(width/image.naturalWidth,height/image.naturalHeight) * scale;
                image.style.width = Math.round(image.naturalWidth*fit) + 'px';
                image.style.height = Math.round(image.naturalHeight*fit) + 'px';
                canvas.scrollLeft = centreX * image.offsetWidth - width/2;
                canvas.scrollTop = centreY * image.offsetHeight - height/2;
            }
            refreshViewer = () => {
                resize(1,.5,.5);
                one('.azp-view-head span',dialog).textContent = (index+1) + ' / ' + (images.length || 1);
                if (!strip) return;
                if (!strip.childElementCount) images.forEach((source,i) => {
                    const button = document.createElement('button');
                    button.type = 'button';
                    button.setAttribute('aria-label',source.getAttribute('aria-label'));
                    button.append(one('img',source).cloneNode());
                    button.addEventListener('click',()=>choose(i));
                    strip.append(button);
                });
                [...strip.children].forEach((el,i) => {
                    el.setAttribute('aria-current',String(i===index));
                    el.tabIndex = i===index ? 0 : -1;
                });
                revealThumb(strip.children[index],strip);
            };
            image.addEventListener('load',()=>resize(scale,.5,.5));
            if (window.ResizeObserver) new ResizeObserver(()=>resize(scale)).observe(canvas);
            else window.addEventListener('resize',()=>resize(scale),{passive:true});
            levels.forEach(button => button.addEventListener('click',()=>resize(Number(button.dataset.scale))));
            dialog.addEventListener('keydown', event => {
                if (event.altKey || event.ctrlKey || event.metaKey) return;
                if (['+','=','-','0'].includes(event.key)) {
                    event.preventDefault();
                    resize(event.key==='0' ? 1 : scale + (event.key==='-' ? -1 : 1));
                } else if (event.target===canvas && scale>1 && event.key.startsWith('Arrow')) {
                    event.preventDefault();
                    if (event.key==='ArrowRight') canvas.scrollLeft+=64;
                    if (event.key==='ArrowLeft') canvas.scrollLeft-=64;
                    if (event.key==='ArrowUp') canvas.scrollTop-=64;
                    if (event.key==='ArrowDown') canvas.scrollTop+=64;
                }
            });
            let drag;
            canvas.addEventListener('pointerdown', e => {
                if (e.pointerType!=='mouse' || e.button || scale===1 || e.target!==image) return;
                drag={x:e.clientX,y:e.clientY,left:canvas.scrollLeft,top:canvas.scrollTop};
                image.setPointerCapture(e.pointerId);
            });
            image.addEventListener('pointermove', e => {
                if (!drag) return;
                const dx=e.clientX-drag.x, dy=e.clientY-drag.y;
                if (Math.abs(dx)+Math.abs(dy)<5) return;
                canvas.scrollLeft=drag.left-dx;
                canvas.scrollTop=drag.top-dy;
                drag.moved=true;
            });
            image.addEventListener('lostpointercapture',()=>{
                if (drag?.moved) swipedUntil=Date.now()+350;
                drag=null;
            });
            image.addEventListener('click',e => {
                if (Date.now()<=swipedUntil) return;
                const rect = image.getBoundingClientRect();
                resize(scale===1 ? 2 : 1,(e.clientX-rect.left)/rect.width,(e.clientY-rect.top)/rect.height);
            });
            dialog.addEventListener('close',()=>{scale=1;drag=null;});
        }
        if (one('.azp-gallery[data-tap-zoom]')) {
            main.addEventListener('click', () => {
                if (Date.now() <= swipedUntil || dialog.open) return;
                zoom.focus({preventScroll:true});
                zoom.click();
            });
        }
        zoom.addEventListener('click', event => {
            if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button) return;
            event.preventDefault();
            galleryPosition=keepPosition(zoom);
            zoom.focus({preventScroll:true});
            dialog.showModal();
            enlarge();
        });
        dialog.addEventListener('close',()=>{
            if (dialog.open) return;
            galleryPosition?.();
            galleryPosition=null;
        });
        one('.azp-dismiss', dialog).addEventListener('click', () => dialog.close());
        dialog.addEventListener('click', event => { if (event.target === dialog) dialog.close(); });
    }

    // Narrow the catalog's own model rows, without treating a text match as proof of compatibility.
    const models = one('.azp-models');
    let savedSearch = null;
    if (models?.nextElementSibling?.matches('ul,ol')) {
        const normalize = s => s.toLowerCase().replaceAll('æ','ae').replaceAll('ø','o')
            .normalize('NFD').replace(/\p{M}/gu,'').replace(/\bvw\b/g,'volkswagen');
        const input = one('input',models);
        const reset = one('.azp-clear',models);
        const entries = [...models.nextElementSibling.children].filter(e => e.tagName === 'LI').map(el => {
            const text = normalize(Array.from(el.childNodes).filter(n => !n.matches?.('.azp-cable,.azp-year-help')).map(n=>n.textContent).join(''));
            const ranges = [...text.matchAll(/\b((?:19|20)\d{2})\s*(?:[-–—]|til)\s*((?:19|20)\d{2})\b/g)];
            const openYear = /\b((?:19|20)\d{2})\s*\+/.exec(text);
            const cable = one('.azp-cable',el);
            const after = cable && /\bcaddy\b.*?\bfra\s+(\d{4})\s+og\s+(?:nyere|frem)/i.exec(text);
            const ask = !/\b(?:19|20)\d{2}\b/.test(text) && one('.azp-year-help',el);
            return {el,text,ranges,cable,from:after ? Number(after[1]) : null,openYear,ask};
        });
        const matches = ({text,ranges,openYear},terms) => terms.every(t => {
            if (/^(?:19|20)\d{2}$/.test(t)) {
                return (openYear && Number(t)>=Number(openYear[1])) ||
                    ranges.some(r => Number(t) >= Number(r[1]) && Number(t) <= Number(r[2])) ||
                    new RegExp('\\b' + t + '\\b').test(text);
            }
            return text.includes(t);
        });
        const filter = () => {
            const terms = normalize(input.value).trim().split(/\s+/).filter(Boolean);
            let count = 0;
            const year = terms.find(t => /^(?:19|20)\d{2}$/.test(t));
            const model = year && terms.filter(term => term!==year);
            let question = '';
            for (const entry of entries) {
                const {el,text,cable,from,ask} = entry;
                const match = matches(entry,terms);
                // Keep explicit contact instructions for a model with no recorded years out of the match count.
                const manual = ask && model?.length && matches(entry,model);
                if (manual) question = ask.textContent;
                el.hidden = !match && !manual && !/^\s*(?:bemærk|bemaerk|obs|vigtigt|merk)\b/i.test(text);
                if (cable) cable.hidden = !!from && !!year && Number(year)<from;
                if (match) count++;
            }
            reset.disabled = terms.length === 0;
            const status = terms.length ? count + (nb?' av ':' af ') + entries.length + (nb?' rader':' rækker') : '';
            one('[role=status]',models).textContent = count ? status : question || status;
            one('a',models).hidden = count > 0 || !!question;
        };
        input.addEventListener('input',filter);
        reset.addEventListener('click',() => {
            input.value = '';
            filter();
            input.focus();
        });
        filter();
        models.hidden = false;
        // Use only the selection already displayed by Bilfinder. No new storage, lookup or compatibility claim.
        if (models.dataset.findSaved) savedSearch = banner => {
            const product = window.azomBilfinderProduct?.product;
            const heading = one('.azf-product-check-top span',banner)?.textContent;
            if (!heading || !Array.isArray(product?.fitments) || product.salgsstop || product.isUniversal ||
                one('.azp-native form')?.id !== 'azp-form-' + product.id ||
                one('a[href*="bil_maerke="]',banner)) return '';
            const shown = normalize(heading);
            for (const fit of product.fitments) {
                if (!fit?.brand_name || !fit.model || fit.check) continue;
                const name = fit.brand_name + ' ' + fit.model;
                const label = normalize(name);
                const start = shown.indexOf(label);
                if (start<0) continue;
                const rest = shown.slice(start+label.length).trim();
                const year = /^\(((?:19|20)\d{2})\)(?:\s|$)/.exec(rest)?.[1];
                if (!year && rest && !/^(?:19|20)\d{2}(?:\b|$)/.test(rest)) continue;
                if (year && !fit.periods?.some(range => Number(year)>=range[0] && Number(year)<=range[1])) continue;
                const query = year ? name + ' ' + year : name;
                if (query.length<=80 && entries.some(e => matches(e,normalize(query).split(/\s+/)))) return query;
            }
            return '';
        };
    }

    // Filtering changes visibility only. Checked extras still belong to the same WooCommerce form.
    const filterBar = one('.azp-filters');
    let updateFilters, revealExtra;
    if (filterBar) {
        const filterButtons = all('[data-filter]',filterBar);
        const rows = all('#azp-items .azp-item[data-group]');
        const info = one('.azp-filter-info');
        const status = one('[role=status]',info);
        let current = 'all';
        updateFilters = () => {
            let visible = 0, elsewhere = 0;
            for (const row of rows) {
                row.hidden = current!=='all' && row.dataset.group!==current;
                if (!row.hidden) visible++;
                else if (one('.azp-choice input:checked',row)) elsewhere++;
            }
            info.hidden = current==='all';
            const text = visible + ' af ' + rows.length + (elsewhere ? ' · ' + elsewhere + ' valgt i andre grupper' : '');
            const message = nb ? text.replace(' af ',' av ') : text;
            if (status.textContent!==message) status.textContent=message;
        };
        function filterBy(group) {
            current = group;
            filterButtons.forEach(b => b.setAttribute('aria-pressed',String(b.dataset.filter===group)));
            updateFilters();
        }
        filterButtons.forEach(b => b.addEventListener('click',()=>filterBy(b.dataset.filter)));
        one('button',info).addEventListener('click',()=>{
            filterBy('all');
            filterButtons[0].focus({preventScroll:true});
        });
        revealExtra = hash => {
            if (current!=='all' && (hash==='#azp-extras' || rows.some(row=>row.hidden && hash==='#'+row.id))) filterBy('all');
        };
        window.addEventListener('hashchange',()=>revealExtra(location.hash));
    }

    // Keep the real list, filters and original warnings together. Links still work without dialog support.
    const modelHeading = one('#azp-part-cars');
    const modelList = models?.nextElementSibling || modelHeading?.nextElementSibling;
    const extraInputs = new Map();
    const inlineChoices = new Map();
    // On WebKit a receipt appearing higher on the page moves the entire description.
    // Measure the actual displacement so browsers with scroll anchoring are left alone.
    function keepPosition(element) {
        if (!element || !root.contains(element)) return;
        const before = element.getBoundingClientRect();
        if (!before.height || before.bottom<=0 || before.top>=innerHeight) return;
        const width = innerWidth;
        return () => {
            if (!element.isConnected || Math.abs(width-innerWidth)>20) return;
            const after = element.getBoundingClientRect();
            const dy = after.top-before.top;
            if (after.height && Math.abs(dy)>1) window.scrollBy({top:dy,behavior:'instant'});
        };
    }
    for (const sheet of all('dialog.azp-sheet')) {
        if (!sheet.showModal) continue;
        const row = sheet.closest('.azp-item');
        const basket = row && one('.azp-choice input',row);
        const toggle = one('.azp-toggle-extra',sheet);
        const links = all('a[data-sheet="' + sheet.id + '"]');
        const shortcuts = links.filter(link=>link.classList.contains('azp-inline'));
        let shortcut, returnPosition;
        if (basket) extraInputs.set(sheet,basket);
        if (basket && shortcuts.length) {
            // A filtered or collapsed accessory row must not hide a dialog opened from the description.
            root.append(sheet);
            inlineChoices.set(basket,shortcuts);
        }
        const slot = one('.azp-fit-rows',sheet);
        if (slot && !modelList?.matches('ul,ol')) continue;
        let origin = null;
        const restoreRows = () => {
            if (!origin) return;
            if (models) origin.before(models);
            origin.replaceWith(modelList);
            origin = null;
        };
        function openSheet(event) {
            if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button) return;
            event.preventDefault();
            // Udesly delegates fragment clicks to the document and scrolls even after preventDefault().
            event.stopPropagation();
            if (sheet.open) return;
            shortcut = shortcuts.includes(event.currentTarget) ? event.currentTarget : null;
            // Some browsers move the document when the modal takes focus. Keep the pre-open anchor.
            returnPosition=keepPosition(shortcut || row);
            if (slot) {
                origin = document.createComment('azp-car-list');
                (models || modelList).before(origin);
                if (models) slot.append(models);
                slot.append(modelList);
            }
            const photo = one('img[data-photo]',sheet);
            if (photo) {
                photo.src = photo.dataset.photo;
                photo.removeAttribute('data-photo');
            }
            if (toggle && basket) {
                one('span',toggle).textContent = basket.checked ? toggle.dataset.remove : toggle.dataset.choose;
                toggle.classList.toggle('is-removal',basket.checked);
                if (prices) prospect(sheet,basket,calculate());
            }
            event.currentTarget.focus({preventScroll:true});
            sheet.showModal();
            if (returnPosition) requestAnimationFrame(()=>{if(sheet.open) returnPosition?.();});
            sheet.scrollTop = 0;
            if (sheet.id==='azp-terms-dialog') showTerms(sheet);
            one('.azp-sheet-body',sheet).scrollTop = 0;
            if (slot && models && innerWidth>700) one('input',models).focus({preventScroll:true});
        }
        for (const link of links) {
            link.setAttribute('aria-haspopup','dialog');
            link.setAttribute('aria-controls',sheet.id);
            link.addEventListener('click',openSheet);
        }
        if (slot && savedSearch) {
            const attach = () => {
                const banner = one('.azp-native .azf-product-check');
                const links = banner && one('.azf-product-check-links',banner);
                if (!links || one('.azp-saved',links)) return;
                const query = savedSearch(banner);
                if (!query) return;
                const input = one('input',models);
                const button = document.createElement('button');
                button.className = 'azp-saved';
                button.type = 'button';
                button.textContent = models.dataset.findSaved;
                button.setAttribute('aria-haspopup','dialog');
                button.setAttribute('aria-controls',sheet.id);
                button.addEventListener('click', event => {
                    if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey || event.button) return;
                    input.value = query;
                    input.dispatchEvent(new Event('input',{bubbles:true}));
                    openSheet(event);
                });
                links.prepend(button);
                one('#azf-clear-saved',links)?.addEventListener('click', () => {
                    if (input.value!==query) return;
                    input.value = '';
                    input.dispatchEvent(new Event('input',{bubbles:true}));
                });
            };
            attach();
            if (document.readyState!=='complete') window.addEventListener('load',attach,{once:true});
        }
        if (toggle && basket) toggle.addEventListener('click',() => {
            const target = shortcut || basket;
            basket.checked = !basket.checked;
            basket.dispatchEvent(new Event('change',{bubbles:true}));
            sheet.close();
            target.focus({preventScroll:true});
            returnPosition?.();
        });
        one('.azp-sheet-close',sheet).addEventListener('click',() => sheet.close());
        sheet.addEventListener('click',event => {
            const link = event.target.closest('a[href^="#"]');
            if (link) {
                if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button) return;
                event.stopPropagation();
                if (link.hash==='#azp-part-cars' && models) one('.azp-clear',models).click();
                restoreRows();
                sheet.close();
            }
            if (event.target!==sheet) return;
            const b=sheet.getBoundingClientRect();
            if (event.clientX<b.left || event.clientX>b.right || event.clientY<b.top || event.clientY>b.bottom) sheet.close();
        });
        sheet.addEventListener('close',()=>{
            if (sheet.open) return;
            restoreRows();
            returnPosition?.();
            returnPosition=shortcut=null;
        });
    }

    const form = one('.azp-native form');
    const add = one('.azp-native .single_add_to_cart_button');
    const qty = one('.azp-native input[name="quantity"]');
    const buySection = one('#azp-buy');
    const fields = form ? all('.wapf-input',form) : [];
    const fieldHint = one('.azp-field-hint');
    const missingField = () => fields.find(field=>field.willValidate && !field.validity.valid);
    const promptFor = field => buySection?.dataset[field.dataset.azpKind || 'options'] || (nb?'Velg variant':'Vælg variant');
    const activeChoices = () => fields.flatMap(field => {
        if (field.disabled || !field.value) return [];
        if (field.matches('select[data-azp-kind]')) return [field.selectedOptions[0].textContent.trim()];
        const label = field.matches('input[type=radio]:checked') && field.closest('label')?.querySelector('.wapf-label-text');
        return label ? [label.textContent.trim()] : [];
    });
    const fieldButtons = new Map();
    function focusField(field) {
        const target = fieldButtons.get(field)?.querySelector('[tabindex="0"]') || field;
        const group = target.closest('.wapf-field-container') || target;
        group.scrollIntoView({block:'center',behavior:'instant'});
        target.focus({preventScroll:true});
        if (fieldHint) {
            fieldHint.hidden=false;
            fieldHint.textContent=promptFor(field);
        }
    }
    for (const select of fields) {
        const panel = select.nextElementSibling;
        if (!select.matches('select:required:not(:disabled)') || !panel?.matches('.azp-field-options')) continue;
        const buttons = all('button[data-value]',panel);
        const choices = [...select.options].filter(o=>o.value);
        if (choices.length!==buttons.length || choices.some((o,i)=>o.disabled || o.value!==buttons[i].dataset.value ||
            o.textContent.trim()!==buttons[i].textContent.trim())) continue;
        const sync = () => {
            buttons.forEach((button,index)=>{
                const checked = select.value===button.dataset.value;
                button.setAttribute('aria-checked',String(checked));
                button.tabIndex = checked || (!select.value && index===0) ? 0 : -1;
            });
        };
        buttons.forEach((button,index)=>{
            button.addEventListener('click',()=>{
                if (select.disabled || choices[index].disabled) return;
                select.value = button.dataset.value;
                select.dispatchEvent(new Event('input',{bubbles:true}));
                select.dispatchEvent(new Event('change',{bubbles:true}));
            });
            button.addEventListener('keydown',event=>{
                if (!['ArrowRight','ArrowDown','ArrowUp','ArrowLeft','Home','End'].includes(event.key)) return;
                event.preventDefault();
                const direction = ['ArrowRight','ArrowDown'].includes(event.key) ? 1 : -1;
                const next = event.key==='Home' ? 0 : event.key==='End' ? buttons.length-1 :
                    (index+direction+buttons.length)%buttons.length;
                buttons[next].click();
                buttons[next].focus({preventScroll:true});
            });
        });
        select.addEventListener('change',sync);
        select.addEventListener('invalid',event=>{
            event.preventDefault();
            if (select===missingField()) focusField(select);
        });
        fieldButtons.set(select,panel);
        select.classList.add('azp-field-source');
        panel.classList.add('is-ready');
        window.addEventListener('pageshow',sync);
        form.addEventListener('reset',()=>requestAnimationFrame(()=>{sync();ready();}));
        sync();
    }
    if (qty?.type === 'number' && !qty.readOnly && root.dataset.steps === '1') {
        const wrap = document.createElement('div');
        wrap.className = 'azp-qty';
        qty.before(wrap);
        function step(direction, label) {
            const button = document.createElement('button');
            button.type = 'button';
            button.textContent = direction === 1 ? '+' : '−';
            button.setAttribute('aria-label', label);
            button.addEventListener('click', () => {
                if (qty.disabled || qty.readOnly || button.getAttribute('aria-disabled')==='true') return;
                if (direction === 1) qty.stepUp();
                else qty.stepDown();
                qty.dispatchEvent(new Event('input',{bubbles:true}));
                qty.dispatchEvent(new Event('change',{bubbles:true}));
            });
            return button;
        }
        const minus = step(-1,nb?'Reduser antall':'Sænk antal');
        const plus = step(1,nb?'Øk antall':'Øg antal');
        wrap.append(minus,qty,plus);
        const limits = () => {
            const value = qty.valueAsNumber;
            const blocked = qty.disabled || qty.readOnly;
            minus.setAttribute('aria-disabled',String(blocked || (qty.min!=='' && value===Number(qty.min))));
            plus.setAttribute('aria-disabled',String(blocked || (qty.max!=='' && value===Number(qty.max))));
        };
        qty.addEventListener('input',limits);
        qty.addEventListener('change',limits);
        window.addEventListener('pageshow',limits);
        if (window.MutationObserver) new MutationObserver(limits).observe(qty,{attributes:true,attributeFilter:['min','max','disabled','readonly']});
        limits();
    }

    const fast = one('.azp-fast');
    const sticky = one('.azp-sticky');
    const price = one('.azp-price');
    const originalPrice = price.innerHTML;
    let activePrice = originalPrice;
    const variant = form?.querySelector('[name="variation_id"]');
    const hint = one('.azp-option-hint');
    let preparingOptions = false;
    const together = one('.azp-together');
    const chosen = one('.azp-count-chosen');
    const defaultCart = chosen?.dataset.bundleLabel && !add?.childElementCount ? add?.textContent : null;
    const checks = all('.azp-choice input');
    const breakdown = one('.azp-breakdown');
    const stickyLink = sticky && (one('a[data-selection]',sticky) || one('a',sticky));
    const defaultLink = stickyLink?.textContent;
    const dockBuy = sticky && one('.azp-dock-buy',sticky);
    const dockReview = sticky && one('.azp-dock-review',sticky);
    const dockUnits = sticky && one('.azp-dock-total small',sticky);
    const order = one('.azp-order');
    const cameraNote = one('.azp-camera-hint');
    const cameraChecks = cameraNote ? checks.filter(input=>input.closest('[data-camera]')) : [];
    const reviewSheet = one('#azp-selection');
    const picker = reviewSheet && one('.azp-picker',reviewSheet);
    const reviewEnabled = !!(reviewSheet?.showModal && (breakdown || picker) && form && add);
    const reviewLines = reviewEnabled && one('.azp-lines',reviewSheet);
    const restore = reviewEnabled && one('.azp-restore',reviewSheet);
    let removed = null;
    let updateDock = () => {};
    let submitting = false;
    const quantityTotal = one('.azp-quantity-total');
    const prices = together || quantityTotal || (sticky?.dataset.format ? sticky : null) || (picker ? reviewSheet : null);
    const format = prices && JSON.parse(prices.dataset.format);
    let activeVariation = null;
    // Buttons have no names and cannot submit the form. Forward only to an exact, enabled native option.
    const pickButtons = picker ? all('button[data-value]',picker) : [];
    const sourceSelect = picker && !variant && fields.length===1 && fieldButtons.has(fields[0]) ? fields[0] : null;
    const radios = !picker || sourceSelect ? [] : variant ? all('.variations-2 input[type=radio][name^="attribute_"]',form) : fields;
    function pickerOptions() {
        if (!reviewEnabled || !picker || !pickButtons.length) return null;
        if (sourceSelect) {
            if (sourceSelect.disabled || sourceSelect.form!==form || !sourceSelect.required) return null;
            const options=[...sourceSelect.options].filter(o=>o.value);
            if (options.length!==pickButtons.length || options.some((option,i)=>option.value!==pickButtons[i].dataset.value ||
                option.textContent.trim()!==pickButtons[i].textContent || option.disabled || option.hidden)) return null;
            return options;
        }
        if (radios.length!==pickButtons.length || (variant && fields.length)) return null;
        if (radios.some((radio,i)=>{
            const label=radio.closest('label');
            const text=variant ? label?.textContent : label?.querySelector('.wapf-label-text')?.textContent;
            return radio.form!==form || radio.type!=='radio' || radio.name!==radios[0].name ||
                radio.value!==pickButtons[i].dataset.value || text?.trim()!==pickButtons[i].textContent;
        })) return null;
        return radios.some(r=>!r.disabled) ? radios : null;
    }
    const currentPick = options => options?.find(o=>!o.disabled && (o.selected || o.checked));
    function confirmedPick(option) {
        if (!option) return false;
        if (!variant) return true;
        const attribute = activeVariation?.attributes?.[option.name];
        return Number(variant.value)>0 && Number(variant.value)===Number(activeVariation?.variation_id)
            && (attribute==='' || attribute===option.value);
    }
    for (const [i,button] of pickButtons.entries()) {
        button.addEventListener('click',()=>{
            const option = pickerOptions()?.[i];
            if (!reviewSheet.open || !option || option.disabled || submitting) return;
            if (sourceSelect) {
                const control = all('button[data-value]',fieldButtons.get(sourceSelect))[i];
                if (control?.dataset.value===option.value) control.click();
            } else if (!option.checked) option.click();
            ready();
        });
    }
    function amount(value) {
        const [whole, fraction] = value.toFixed(format.decimals).split('.');
        const grouped = whole.replace(/\B(?=(\d{3})+(?!\d))/g,format.thousand);
        const number = grouped + (fraction ? format.decimal + fraction : '');
        return format.format.replace('%1$s',format.currency).replace('%2$s',number);
    }
    function calculate() {
        const picked = checks.filter(c => c.checked);
        const base = variant ? activeVariation?.display_price : prices.dataset.base;
        const value = Number(qty?.value ?? 1);
        const valid = value > 0 && (!qty || qty.validity.valid);
        const priced = valid && base != null && base !== '' && Number.isFinite(Number(base)) &&
            (!variant || !picker || confirmedPick(currentPick(pickerOptions()))) &&
            !add.disabled && !add.classList.contains('disabled');
        const total = priced ? Number(base)*value + picked.reduce((s,c)=>s+Number(c.dataset.price),0) : null;
        return {picked,base,value,valid,priced,total};
    }
    function prospect(sheet,input,{priced,total}) {
        const price = one('.azp-prospect',sheet);
        if (!price) return;
        const next = total + (input.checked ? -1 : 1)*Number(input.dataset.price);
        price.hidden = !priced || !Number.isFinite(next) || next<0;
        if (price.hidden) return;
        one('span',price).textContent = input.checked ? price.dataset.without : price.dataset.with;
        one('strong',price).textContent = amount(next);
    }
    function changeExtra(input,checked) {
        input.checked = checked;
        input.dispatchEvent(new Event('change',{bubbles:true}));
    }
    function renderLines(list,{picked,value,base,priced}) {
        const inReview = list===reviewLines;
        list.replaceChildren();
        if (!picked.length && !inReview) return;
        function line(name, cost, input) {
            if (inReview && !input) {
                one('.azp-review-main span',reviewSheet).textContent = name;
                const linePrice=one('.azp-review-main strong',reviewSheet);
                if (!priced && variant && picker && !Number(variant.value)) linePrice.innerHTML=originalPrice;
                else linePrice.textContent=cost;
                return;
            }
            const li = document.createElement('li');
            const title = document.createElement('span');
            const price = document.createElement('strong');
            title.textContent = name;
            price.textContent = cost;
            li.append(title,price);
            if (input) {
                const remove = document.createElement('button');
                remove.type = 'button';
                remove.setAttribute('aria-label',breakdown.dataset.remove + ' ' + name);
                remove.textContent = '×';
                remove.addEventListener('click',() => {
                    const index = picked.indexOf(input);
                    if (inReview) {
                        removed = input;
                        restore.hidden = false;
                        const notice = one('span',restore);
                        notice.textContent = notice.dataset.removed + ' · ' + name;
                    }
                    changeExtra(input,false);
                    const remaining = all('button',list);
                    (remaining[index] || remaining.at(-1) || (inReview ? one('button',restore) : input)).focus();
                });
                li.append(remove);
            }
            list.append(li);
        }
        // Udesly renders a radio and a select with the same attribute name.
        const options = new Map();
        if (variant) {
            for (const control of all('input[type="radio"][name^="attribute_"]:checked,select[name^="attribute_"]',form)) {
                if (control.value) options.set(control.name,control.selectedOptions?.[0]?.textContent.trim() || control.value);
            }
        }
        const title = (breakdown || reviewSheet).dataset.product;
        const description = inReview && picker && !picker.hidden ? title : [title,...options.values(),...activeChoices()].join(' · ');
        line((priced ? value + ' × ' : '') + description,priced ? amount(Number(base)*value) : '–');
        for (const input of picked) {
            const row = input.closest('.azp-item');
            const name = one('.azp-extra-info strong',row)?.textContent || input.getAttribute('aria-label');
            line((inReview ? '1 × ' : '') + name,amount(Number(input.dataset.price)),input);
        }
    }
    function renderReview(state,cameraPair) {
        const {picked,priced,total,valid,value} = state;
        const options = pickerOptions();
        const selected = currentPick(options);
        const waiting = !!options && !confirmedPick(selected);
        if (picker) {
            picker.hidden = !options;
            if (options) {
                pickButtons.forEach((button,i)=>{
                    button.disabled = options[i].disabled;
                    button.setAttribute('aria-pressed',String(options[i]===selected));
                });
                const status = one('small',picker);
                status.hidden = !selected || !variant || (!waiting && priced);
                if (!status.hidden) status.textContent = hint && !hint.hidden ? hint.textContent : hint?.dataset.loading || '';
            }
        }
        renderLines(reviewLines,state);
        const note = one('.azp-camera-note',reviewSheet);
        if (note) note.hidden = !cameraPair;
        const amountRow = one('.azp-review-price',reviewSheet);
        amountRow.hidden = !priced;
        one('strong',amountRow).textContent = priced ? amount(total) : '';
        const stepper = one('.azp-stepper',reviewSheet);
        const steps = all('.azp-qty button',form);
        stepper.hidden = steps.length!==2 || !valid || qty.disabled || qty.readOnly;
        if (!stepper.hidden) {
            one('span',stepper).textContent = value;
            all('button',stepper).forEach((btn,i)=>btn.setAttribute('aria-disabled',steps[i].getAttribute('aria-disabled')));
        }
        const edit = one('.azp-edit',reviewSheet);
        edit.hidden = !!options || (!variant && !fields.some(field=>!field.disabled && field.type!=='hidden'));
        one('.azp-adjust',reviewSheet).hidden = edit.hidden && stepper.hidden;
        const action = one('.azp-review-action',reviewSheet);
        const field = missingField();
        const prompt = field ? promptFor(field) : !valid ? (nb?'Sjekk antallet':'Tjek antal') :
            !priced ? (buySection?.dataset.options || (nb?'Velg variant':'Vælg variant')) : '';
        const correction = !!prompt && (!options || !valid);
        action.disabled = !correction && (waiting || !!prompt);
        action.classList.toggle('is-correction',correction);
        one('span',action).textContent = correction ? prompt : (picked.length ? action.dataset.bundle : action.dataset.cart);
    }
    function selection(event) {
        if (!add) return;
        updateFilters?.();
        for (const [input,links] of inlineChoices) {
            for (const link of links) {
                link.classList.toggle('is-chosen',input.checked);
                const title = link.dataset.name || (link.dataset.name=link.getAttribute('aria-label') || link.textContent.trim());
                const label = input.checked ? title + ' · ' + (one('.azp-choice span:last-child',input.closest('.azp-item'))?.textContent || 'Valgt') : title;
                if (link.getAttribute('aria-label')!==label) link.setAttribute('aria-label',label);
            }
        }
        if (!prices) { updateDock(); return; }
        const state = calculate();
        const {picked,base,value,valid,priced,total} = state;
        if (defaultCart) {
            const label = picked.length ? chosen.dataset.bundleLabel : defaultCart;
            if (add.textContent!==label) add.textContent=label;
        }
        const cameraPair = cameraChecks.length===2 && cameraChecks.every(c=>c.checked);
        if (cameraNote) {
            if (cameraPair && cameraChecks.includes(event?.target)) event.target.closest('.azp-item').after(cameraNote);
            cameraNote.hidden = !cameraPair;
        }
        const quick = one('dialog.azp-quick[open]');
        if (quick && extraInputs.has(quick)) prospect(quick,extraInputs.get(quick),state);
        if (breakdown) renderLines(one('ul',breakdown),state);
        if (reviewEnabled && reviewSheet.open) renderReview(state,cameraPair);
        if (together) together.hidden = chosen.hidden = !picked.length;
        if (sticky) one('strong',sticky).innerHTML = activePrice;
        if (quantityTotal) {
            quantityTotal.hidden = !priced || value<=1 || picked.length>0;
            if (!quantityTotal.hidden) {
                const total = amount(Number(base) * value);
                one('span',quantityTotal).textContent = value + ' × ' + amount(Number(base));
                one('strong',quantityTotal).textContent = total;
            }
        }
        if (sticky && priced && value>1 && !picked.length) one('strong',sticky).textContent=amount(Number(base)*value);
        if (stickyLink && !dockReview) {
            const showChoices = picked.length && breakdown;
            stickyLink.href = showChoices ? '#azp-combination' : '#azp-buy';
            stickyLink.textContent = showChoices ? stickyLink.dataset.selection + ' (' + picked.length + ')' : defaultLink;
        }
        if (!picked.length) {
            updateDock();
            return;
        }
        const sum = priced ? amount(total) : '';
        one('.azp-estimate',together).hidden = !priced;
        one('.azp-estimate strong',together).textContent = sum;
        if (sum && sticky) one('strong',sticky).textContent = sum;
        const required = missingField();
        order.hidden = !priced || !!required;
        const go = one('.azp-choose-option',together);
        go.hidden = !order.hidden;
        const chooseHere = order.hidden && valid && innerWidth<=900 && pickerOptions();
        reviewLink(go,!!chooseHere);
        if (order.hidden) go.textContent = chooseHere ? one('#azp-picker-title',picker).textContent :
            (required ? promptFor(required) : !valid ? (nb?'Sjekk antallet':'Tjek antal') : (nb?'Velg variant først':'Vælg variant først')) + ' ↑';
        const caption = chosen.dataset.caption || (nb?'Ditt valg':'Dit valg');
        chosen.textContent = caption + ' (' + picked.length + ')' + (sum?' · ' + sum:'');
        updateDock();
    }
    function ready() {
        if (variant && add) {
            const missing = !(Number(variant.value) > 0);
            const blocked = activeVariation && (!activeVariation.is_purchasable || !activeVariation.is_in_stock || !activeVariation.variation_is_visible);
            add.disabled = missing || !!blocked;
            if (hint) {
                hint.hidden = !add.disabled;
                hint.textContent = preparingOptions && !activeVariation ? hint.dataset.loading :
                    blocked ? (nb?'Denne varianten er ikke tilgjengelig.':'Denne variant er ikke tilgængelig.') :
                    (nb?'Velg en variant for å fortsette.':'Vælg en variant for at fortsætte.');
            }
        }
        if (fast) fast.disabled = !add || add.disabled || add.classList.contains('disabled') || !!missingField();
        if (fieldHint && !missingField()) fieldHint.hidden = true;
        selection();
    }
    function reviewLink(link,active) {
        if (!reviewEnabled || !link) return;
        if (active) {
            link.setAttribute('aria-haspopup','dialog');
            link.setAttribute('aria-controls',reviewSheet.id);
        } else {
            link.removeAttribute('aria-haspopup');
            link.removeAttribute('aria-controls');
        }
    }
    if (reviewEnabled) {
        let opener, stay;
        const body = one('.azp-sheet-body',reviewSheet);
        const action = one('.azp-review-action',reviewSheet);
        const chooseOption = one('.azp-choose-option');
        for (const link of [chosen,dockReview,stickyLink,chooseOption].filter(Boolean)) {
            if (link===chosen || link===dockReview) reviewLink(link,true);
            link.addEventListener('click',event=>{
                if (event.button || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
                const pick = link.hash==='#azp-buy' && link.hasAttribute('aria-haspopup') && innerWidth<=900 && pickerOptions();
                if (!pick && (link.hash!=='#azp-combination' || !checks.some(c=>c.checked))) return;
                event.preventDefault();
                event.stopPropagation();
                if (submitting || reviewSheet.open) return;
                opener = link;
                const reading=document.elementFromPoint?.(innerWidth/2,innerHeight/2);
                stay=keepPosition(reading?.closest('.azp-item,.azp-copy-body p,.azp-copy-body li,.azp-tags,.azp-film-slot,.azp-reviews'));
                removed = null;
                restore.hidden = true;
                renderReview(calculate(),cameraChecks.length===2 && cameraChecks.every(c=>c.checked));
                reviewSheet.showModal();
                reviewSheet.scrollTop = 0;
                body.scrollTop = 0;
            });
        }
        function finishReview() {
            if (reviewSheet.open) return;
            stay?.();
            stay=null;
            updateDock();
            if (opener) {
                let target = opener;
                if (opener===chosen && chosen.hidden) target = add;
                if (opener===chooseOption && opener.hidden) target = order && !order.hidden ? order : add;
                else if (opener!==chosen && opener!==chooseOption && sticky?.hidden) target = removed && !removed.closest('[hidden]') ? removed : add;
                else if (opener!==chosen && opener.hidden) target = dockBuy && !dockBuy.hidden ? dockBuy : stickyLink;
                target.focus({preventScroll:true});
            }
            opener = removed = null;
            restore.hidden = true;
            reviewLines.replaceChildren();
        }
        // The dock is hidden while a dialog is open. Restore focus as soon as it is visible again,
        // including when a browser delays the native close event until the next paint.
        if (window.MutationObserver) new MutationObserver(finishReview).observe(reviewSheet,{attributes:true,attributeFilter:['open']});
        reviewSheet.addEventListener('close',finishReview);
        all('.azp-stepper button',reviewSheet).forEach((button,index)=>{
            button.addEventListener('click',()=>all('.azp-qty button',form)[index]?.click());
        });
        one('button',restore).addEventListener('click',()=>{
            if (!removed || removed.disabled) return;
            const input = removed;
            removed = null;
            restore.hidden = true;
            changeExtra(input,true);
            const index = checks.filter(c=>c.checked).indexOf(input);
            all('button',reviewLines)[index]?.focus();
        });
        function editPurchase() {
            const field = missingField();
            if (field) { focusField(field); return; }
            const invalid = qty && (!qty.validity.valid || Number(qty.value)<=0);
            const selected = fields.find(f=>!f.disabled && (f.checked || f.tagName==='SELECT'));
            const choice = variant && (one('.variations-2 input:checked',form) ||
                one('.variations-2 input:not(:disabled)',form) || one('select',form));
            const target = (invalid && qty) || choice || fieldButtons.get(selected)?.querySelector('[tabindex="0"]') ||
                selected || buySection;
            target?.scrollIntoView({block:'center',behavior:'instant'});
            target?.focus({preventScroll:true});
        }
        one('.azp-edit',reviewSheet).addEventListener('click',()=>{
            opener = null;
            reviewSheet.close();
            editPurchase();
        });
        action.addEventListener('click',()=>{
            if (submitting || !reviewSheet.open) return;
            ready();
            if (action.disabled) return;
            opener = null;
            reviewSheet.close();
            if (action.classList.contains('is-correction')) editPurchase();
            else if (!add.disabled && form.reportValidity()) add.click();
        });
    }
    if (form && add) {
        for (const [i,row] of all('.variations-2',form).entries()) {
            const title = one('.variation-title',row);
            const group = one('.values',row);
            if (!title || !group || !one('input[type=radio]',group)) continue;
            if (!title.id) title.id = 'azp-attribute-' + i;
            group.setAttribute('role','radiogroup');
            group.setAttribute('aria-labelledby',title.id);
        }
        const feedback = one('.azp-feedback[data-pending]');
        let resetTimer;
        function settle() {
            clearTimeout(resetTimer);
            submitting = false;
            root.classList.remove('azp-submitting');
            form.removeAttribute('aria-busy');
            if (feedback) feedback.textContent = '';
            updateDock();
        }
        // Keep the native submitter successful. Disabling it here would strip WooCommerce's add-to-cart field.
        form.addEventListener('submit', event => {
            if (submitting) { event.preventDefault(); return; }
            if (event.defaultPrevented) return;
            submitting = true;
            root.classList.add('azp-submitting');
            form.setAttribute('aria-busy','true');
            if (feedback) feedback.textContent = feedback.dataset.pending;
            queueMicrotask(() => { if (event.defaultPrevented) settle(); });
            resetTimer = setTimeout(settle,15000);
        });
        window.addEventListener('pageshow',settle);
        fields.forEach(field=>field.addEventListener('change',ready));
        one('.azp-choose-option')?.addEventListener('click',event=>{
            if (event.defaultPrevented) return;
            const field = missingField();
            if (!field || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button) return;
            event.preventDefault();
            event.stopPropagation();
            focusField(field);
        });
        checks.forEach(c => c.addEventListener('change',event=>{
            const stay = one('dialog[open]') ? null : keepPosition(c.closest('.azp-item'));
            selection(event);
            stay?.();
        }));
        qty?.addEventListener('input',selection);
        qty?.addEventListener('change',selection);
        order?.addEventListener('click',() => {
            if (!submitting && form.reportValidity() && !add.disabled && checks.some(c => c.checked)) add.click();
        });
        window.addEventListener('pageshow',selection);
        ready();
        if (fast && form.dataset.azpFast && form.requestSubmit) {
            fast.addEventListener('click', () => {
                ready();
                if (submitting || fast.disabled || !form.reportValidity()) return;
                const intent = document.createElement('input');
                intent.type = 'hidden';
                intent.name = 'azp_fast';
                intent.value = form.dataset.azpFast;
                form.append(intent);
                try { form.requestSubmit(add); }
                finally { intent.remove(); }
            });
        } else if (fast) fast.hidden = true;
        if (window.jQuery && variant) {
            // Udesly briefly disables all radios before WooCommerce's available values are applied.
            // Reflect that first sync without enabling a radio or guessing anything about stock.
            const choices = all('.variations-2 input[type=radio][name^="attribute_"]',form);
            if (choices.length && hint?.dataset.loading && window.MutationObserver) {
                const reflect = waiting => {
                    if (preparingOptions===waiting) return;
                    preparingOptions = waiting;
                    form.classList.toggle('azp-preparing',waiting);
                    for (const row of all('.variations-2 .values',form)) row.setAttribute('aria-busy',String(waiting));
                    ready();
                };
                const sync = () => reflect(!activeVariation && choices.every(control=>control.disabled));
                const initial = new MutationObserver(sync);
                for (const control of choices) initial.observe(control,{attributes:true,attributeFilter:['disabled']});
                sync();
                setTimeout(()=>{initial.disconnect();reflect(false);},1800);
            }
            const jq = window.jQuery;
            const update = html => {
                price.innerHTML = html || originalPrice;
                activePrice = price.innerHTML;
                if (sticky) one('strong', sticky).innerHTML = activePrice;
                requestAnimationFrame(ready);
            };
            jq(form).on('found_variation.azp', (event, item) => {
                activeVariation = item;
                update(item?.price_html);
                const photo = item?.image?.full_src;
                const i = images.findIndex(link => link.href === photo);
                if (i !== -1) choose(i);
            }).on('reset_data.azp hide_variation.azp', () => {
                activeVariation = null;
                update('');
            });
            jq(variant).on('change.azp', ready);
            new MutationObserver(ready).observe(add,{attributes:true,attributeFilter:['class']});
        }
    }
    if (sticky && add && window.IntersectionObserver) {
        const radio = one('.variations-2 input[type=radio]',form);
        const options = one('.variations-2',form);
        const note = one('.azp-note');
        const productName = one('#azp-dock-product',sticky)?.textContent.trim();
        const colour = /farve|farge|colour|color/.test(radio?.name || '');
        const setText = (el,value) => {
            if (el && el.textContent!==value) el.textContent=value;
        };
        let currentMode = '';
        const check = () => {
            if (!root.isConnected) return;
            const mobile = innerWidth<=900;
            const box = add.getBoundingClientRect();
            const top = Math.max(0,header?.getBoundingClientRect().bottom || 0);
            const above = box.bottom<=top;
            // Prioritise fit warnings and actual choices over a shortcut to them.
            const beforeForm = mobile && sticky.dataset.early==='1' && box.top>=innerHeight;
            const early = beforeForm && ![options,note,one('.azp-success'),one('.wapf-field-container'),one('.azf-product-check')].some(element=>{
                const area = element?.getBoundingClientRect();
                return area && area.height>0 && area.top<innerHeight && area.bottom>top;
            });
            const bounds = root.getBoundingClientRect();
            // End the dock with this product, before the theme's related cards can cover its CTA.
            const past = bounds.height>0 && bounds.bottom<=innerHeight;
            const summaryAction = order?.hidden ? one('.azp-choose-option') : order;
            const selected = together && !together.hidden && summaryAction?.getBoundingClientRect();
            const summaryInView = selected && selected.top<innerHeight && selected.bottom>top;
            const occluded = document.querySelector('dialog[open],.cky-consent-container:not(.cky-hide),.cky-modal-open,.fkcart-show,.fkcart-drawer-open,.nav02 .w-nav-button.w--open');
            const editing = mobile && document.activeElement?.matches('input:not([type=checkbox],[type=radio]),textarea,select,[contenteditable=true]');
            const hide = past || (!above && !early) || !!occluded || !!editing || !!summaryInView || innerHeight-top<210;
            if (sticky.hidden!==hide) sticky.hidden = hide;
            if (!stickyLink || !dockReview) return;
            const picked = checks.filter(c=>c.checked).length;
            const units = Number(qty?.value ?? 1);
            const invalid = units<=0 || (qty && !qty.validity.valid);
            const required = missingField();
            const optionsHere = mobile && above && !invalid ? pickerOptions() : null;
            const selectedOption = currentPick(optionsHere);
            const missing = required || add.disabled || add.classList.contains('disabled') || (optionsHere && !confirmedPick(selectedOption)) ||
                (variant && (!(Number(variant.value)>0) || !activeVariation));
            const direct = mobile && above && dockBuy && !missing && !invalid && (!picked || !order?.hidden);
            const review = !!picked && !!breakdown;
            const label = stickyLink.dataset.selection + ' (' + picked + ')';
            const mode = [!!direct,mobile,above,!!missing,!!invalid,units,picked,required?.name,!!optionsHere,selectedOption?.value,...activeChoices()].join('/');
            if (currentMode === mode) return;
            currentMode = mode;
            stickyLink.hidden = !!direct;
            if (dockBuy) {
                dockBuy.hidden = !direct;
                setText(dockBuy,picked?sticky.dataset.bundle:sticky.dataset.cart);
            }
            const changeChoice = !!(direct && optionsHere && selectedOption && !review);
            dockReview.classList.toggle('is-choice',changeChoice);
            dockReview.hidden = !direct || (!review && !changeChoice);
            if (changeChoice) {
                dockReview.href='#azp-buy';
                const name=pickButtons[optionsHere.indexOf(selectedOption)].textContent;
                setText(dockReview,name);
                dockReview.setAttribute('aria-label',name + ' · ' + one('.azp-edit',reviewSheet).textContent);
            } else dockReview.removeAttribute('aria-label');
            if (direct && review) {
                dockReview.href='#azp-combination';
                setText(dockReview,label);
            }
            const showName = units===1 && !picked;
            dockUnits.hidden = !direct || review || changeChoice || (showName && !productName);
            dockUnits.classList.toggle('azp-dock-title',showName);
            if (!dockUnits.hidden) setText(dockUnits,showName ? activeChoices()[0] || productName : units+' stk.'+(picked?' + '+picked+' tilbehør':''));
            const goToSelection = review && (!mobile || (above && !missing && !invalid));
            stickyLink.href = goToSelection ? '#azp-combination' : '#azp-buy';
            const pickHere = optionsHere && missing;
            reviewLink(stickyLink,goToSelection || !!pickHere);
            setText(stickyLink,goToSelection ? label : pickHere ? one('#azp-picker-title',picker).textContent :
                mobile && required ? promptFor(required) : mobile && missing && variant ?
                (colour ? sticky.dataset.colour : sticky.dataset.options) :
                mobile && invalid ? sticky.dataset.amount : defaultLink);
        };
        updateDock = check;
        dockBuy?.addEventListener('click',() => {
            if (submitting) return;
            ready();
            if (sticky.hidden || dockBuy.hidden || add.disabled || !form.reportValidity()) return;
            add.click();
        });
        stickyLink?.addEventListener('click',event => {
            if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button ||
                innerWidth>900 || stickyLink.hash!=='#azp-buy') return;
            event.preventDefault();
            event.stopPropagation();
            const field = missingField();
            if (field) { focusField(field); return; }
            const invalid = qty && (!qty.validity.valid || Number(qty.value)<=0);
            const choice = variant && add.disabled && (one('.variations-2 input[type=radio]:not(:disabled)',form) || one('select',form));
            const focus = choice || (invalid && qty) || one('#azp-buy');
            const target = note && note.getBoundingClientRect().top>0 ? note : one('#azp-buy');
            target?.scrollIntoView({block:'start',behavior:'instant'});
            focus?.focus({preventScroll:true});
        });
        const watch = new IntersectionObserver(check,{threshold:[0,1]});
        if (picker) window.addEventListener('resize',()=>selection(),{passive:true});
        watch.observe(add);
        if (window.ResizeObserver) new ResizeObserver(check).observe(root);
        if (options) watch.observe(options);
        if (one('.wapf-field-container')) watch.observe(one('.wapf-field-container'));
        if (note) watch.observe(note);
        document.fonts?.ready.then(check);
        if (together) watch.observe(together);
        window.addEventListener('resize',check,{passive:true});
        document.addEventListener('focusin',check);
        document.addEventListener('focusout',() => requestAnimationFrame(check));
        dialog?.addEventListener('close',check);
        if (window.MutationObserver) {
            const state = new MutationObserver(check);
            for (const el of document.querySelectorAll('body,.cky-consent-container,.fkcart-modal,.nav02 .w-nav-button')) {
                state.observe(el,{attributes:true,attributeFilter:['class']});
            }
            for (const el of document.querySelectorAll('dialog')) state.observe(el,{attributes:true,attributeFilter:['open']});
        }
        let pending = false;
        window.addEventListener('scroll', () => {
            if (pending) return;
            pending = true;
            requestAnimationFrame(() => { check(); pending = false; });
        },{passive:true});
        check();
    }
    if (window.jQuery) {
        window.jQuery(document.body).on('added_to_cart.azp', (event, fragments, hash, button) => {
            const row = button?.[0]?.closest('#azp-extras .azp-item');
            if (!row) return;
            one('.azp-extras .azp-feedback').textContent = one('strong',row).textContent + (nb?' er lagt i handlekurven.':' er lagt i kurven.');
        });
    }
    all('.azp-film').forEach(link => link.addEventListener('click', event => {
        if (event.metaKey || event.ctrlKey || !/^[\w-]{11}$/.test(link.dataset.film)) return;
        // Respect the shop's consent API. A denied embed remains a normal external YouTube link.
        if (typeof window.wp_has_consent === 'function' && !window.wp_has_consent('marketing')) return;
        if (document.cookie.includes('cookieyes-consent=') && !/advertisement(?::|%3A)yes/i.test(document.cookie)) return;
        event.preventDefault();
        const iframe = document.createElement('iframe');
        iframe.title = link.firstElementChild.nextElementSibling.firstChild.textContent;
        iframe.src = 'https://www.youtube-nocookie.com/embed/' + link.dataset.film + '?rel=0&hl=' + root.lang;
        iframe.allowFullscreen = true;
        iframe.allow = 'encrypted-media; picture-in-picture; fullscreen';
        iframe.referrerPolicy = 'strict-origin-when-cross-origin';
        link.parentNode.prepend(iframe);
        link.removeAttribute('data-film');
        link.className = 'azp-watch-external';
        link.textContent = nb?'Åpne på YouTube ↗':'Åbn på YouTube ↗';
        iframe.focus();
    }));
    // Localize only Wiser's known interface fields. Never rewrite a review, author, score or verification state.
    const labels = {
        'Verifisert':nb?'Verifisert':'Verificeret',
        'Flere attester ⤍':'Flere anmeldelser ⤍',
        'Sorter etter:':nb?'Sorter etter:':'Sortér efter:',
        'Høyeste vurdering':nb?'Høyeste vurdering':'Højeste bedømmelse',
        'Laveste vurdering':nb?'Laveste vurdering':'Laveste bedømmelse',
        'Bilder først':nb?'Bilder først':'Billeder først',
        'Last inn mer':nb?'Last inn mer':'Vis flere',
        'Søk i anmeldelser':nb?'Søk i anmeldelser':'Søg i anmeldelser',
        'Search question':nb?'Søk i spørsmål':'Søg i spørgsmål'
    };
    const reviewFields = '.Wsrspfapp-review-count,.WsNudge-rev-item-verify,.WsrsMain1-rev-item-verify,.WsNudge-carousel-cTa,.Wsrspfapp-sortselect-label,.Wsrspfapp-sort-dropdown option,.Wsrspfapp-ldmr-btn-txt span';
    function translateWidget(el) {
        for (const field of all(reviewFields,el)) {
            if (field.childElementCount) continue;
            const text = field.textContent.trim();
            const match = /^\((\d+) Reviews?\)$/i.exec(text);
            const next = match ? '(' + match[1] + (match[1] === '1' ? ' anmeldelse)' : ' anmeldelser)') : labels[text];
            if (typeof next === 'string' && next !== text) field.textContent = next;
        }
        for (const input of all('.Wsrspfapp-review-search[placeholder]',el)) {
            const next = labels[input.placeholder];
            if (typeof next === 'string' && next !== input.placeholder) input.placeholder = next;
        }
    }
    for (const widget of all('.wiser_review')) {
        translateWidget(widget);
        if (window.MutationObserver) {
            let scheduled = false;
            const observer = new MutationObserver(() => {
                if (scheduled) return;
                scheduled = true;
                requestAnimationFrame(() => { translateWidget(widget); scheduled = false; });
            });
            observer.observe(widget,{childList:true,subtree:true});
        }
    }
    const rating = one('.wsr_rating');
    const reviews = one('#azp-reviews');
    if (rating && reviews) {
        reviews.tabIndex = -1;
        rating.setAttribute('role','link');
        rating.setAttribute('aria-label',one('h2',reviews).textContent);
        rating.tabIndex = 0;
        rating.addEventListener('keydown',event => {
            if (event.key !== 'Enter' && event.key !== ' ') return;
            event.preventDefault();
            reviews.focus({preventScroll:true});
            reviews.scrollIntoView({block:'start'});
        });
    }
    const copy = one('.azp-copy');
    if (copy && !navigator.clipboard) copy.hidden = true;
    copy?.addEventListener('click', async () => {
        try {
            await navigator.clipboard.writeText(document.querySelector('link[rel="canonical"]')?.href || location.origin + location.pathname);
            copy.textContent = nb?'Lenke kopiert':'Link kopieret';
        } catch { copy.textContent = nb?'Kopier adressen i nettleseren':'Kopiér adressen i browseren'; }
    });
    all('a[href^="#azp-"],a[data-selection]').forEach(link => link.addEventListener('click', event => {
        if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button) return;
        // Keep native fragment focus and the product page's CSS scroll margins.
        if (!link.closest('.azp-sheet')) event.stopPropagation();
        if (!/^#azp-(extras|combination|extra-\d+)$/.test(link.hash)) return;
        revealExtra?.(link.hash);
        const el = one('.azp-fold details');
        if (el) el.open = true;
    }));
    root.classList.add('is-ready');
})();
