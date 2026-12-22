(() => {
  'use strict';
  const byId = id => document.getElementById('azmc-' + id);
  const openButton = byId('open'), panel = document.getElementById('azmc');
  if (!panel || !openButton || !byId('data') || !panel.showModal || !window.fetch || panel.dataset.ready) return;
  const cfg = JSON.parse(byId('data').textContent);
  const {options: opt, labels: t} = cfg;
  const body = byId('body'), footer = byId('foot'), status = byId('status'), error = byId('error');
  const count = byId('count');
  let nonce = '', busy = false, again = false, pendingOpen = false, timer, feedback, dirty = true;
  let quantity = Number(cfg.count), lastFocus, channel, couponCode = '';
  let seenHash = cfg.hash || '', notice = '';
  const locale = cfg.lang === 'nb' ? 'nb-NO' : 'da-DK';
  const canEdit = () => !cfg.readOnly && Boolean(nonce);
  function cartHash() {
    try { return document.cookie.match(/(?:^|;\s*)woocommerce_cart_hash=([^;]+)/)?.[1] || ''; }
    catch { return null; }
  }
  function sessionChanged() {
    const hash = cartHash();
    return hash !== null && seenHash !== null && hash !== seenHash;
  }

  function el(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = 'azmc-' + cls;
    if (text !== undefined) n.textContent = text;
    return n;
  }
  // Store API titles, metadata and notices may contain encoded entities or formatting.
  function plain(value) {
    const text = String(value ?? '').replace(/<[^>]*>/g, ' ');
    const decoder = document.createElement('textarea');
    decoder.innerHTML = text.replace(/</g,'&lt;').replace(/>/g,'&gt;');
    return decoder.value.replace(/\s+/g,' ').trim();
  }
  function url(value) {
    if (!value) return '';
    try {
      const u = new URL(value,location.origin);
      return u.protocol === 'https:' || (location.protocol === 'http:' && u.protocol === 'http:') ? u.href : '';
    } catch { return ''; }
  }
  function link(label, href, cls) {
    const a = el('a', cls, label);
    a.href = url(href) || cfg.cart;
    return a;
  }
  function button(label, action, cls, aria) {
    const b = el('button', cls, label);
    b.type = 'button';
    b.dataset.az = action;
    if (aria) b.setAttribute('aria-label', aria);
    return b;
  }
  function setCount(n) {
    quantity = Math.max(0,Number(n) || 0);
    count.textContent = quantity;
    count.hidden = !quantity && !opt.zero;
    openButton.setAttribute('aria-label', t.title + ' (' + quantity + ')');
  }
  // Store API money is expressed as integers in the currency's smallest unit.
  function minor(value) {
    if ((typeof value !== 'string' && typeof value !== 'number') ||
        !/^-?\d+$/.test(value) || !Number.isSafeInteger(Number(value))) throw new Error();
    return Number(value);
  }
  function cost(values,key) {
    const tax = cfg.includeTax === false ? 0 : minor(values[key + '_tax'] ?? 0);
    return minor(values[key]) + tax;
  }
  function formatMoney(totals) {
    const places = Number(totals.currency_minor_unit ?? 2);
    if (!Number.isInteger(places) || places < 0 || places > 10) throw new Error();
    const formatter = new Intl.NumberFormat(locale,{style:'currency',currency:totals.currency_code,
      minimumFractionDigits:places,maximumFractionDigits:places});
    return amount => formatter.format(minor(amount)/Math.pow(10,places));
  }
  function thumb(item) {
    const src = url(item.images?.[0]?.thumbnail || item.images?.[0]?.src);
    if (!src || !opt.photos) return null;
    const img = el('img','image');
    img.src = src;
    img.alt = '';
    img.loading = 'lazy';
    img.addEventListener('error', () => img.remove(), {once:true});
    return img;
  }
  function metaLabel(attr) {
    const label = plain(attr.attribute || attr.key || attr.name).replace(/\s*:+$/u, '').trim();
    // Imported variants can use a required form prompt as their attribute name.
    if (attr.attribute && /^\*?\s*(?:vælg|velg)\s+(?:farve|farge)$/iu.test(label)) {
      return cfg.lang === 'nb' ? 'Farge' : 'Farve';
    }
    return label;
  }
  function row(item, money) {
    const line = el('li','item'), name = plain(item.name), img = thumb(item);
    const desc = el('div','description');
    if (img) line.append(img);
    desc.append(opt.products && url(item.permalink) ? link(name,item.permalink,'name') : el('strong','name',name));
    for (const attr of [...(item.variation || []), ...(item.item_data || [])]) {
      if (attr.hidden || attr.__experimental_woocommerce_blocks_hidden) continue;
      const label = metaLabel(attr);
      const value = plain(attr.display || attr.value);
      if (value) desc.append(el('div','meta',(label ? label + ': ' : '') + value));
    }
    const actions = el('div','actions');
    const q = Number(item.quantity), limits = item.quantity_limits || {};
    const step = Number(limits.multiple_of ?? 1);
    const min = Number(limits.minimum ?? 1);
    const max = limits.maximum == null ? Infinity : Number(limits.maximum);
    if (!Number.isFinite(q) || q <= 0 || !item.key) throw new Error();
    if (canEdit() && opt.quantity && limits.editable !== false && min < max && min > 0 && step > 0) {
      const group = el('div','qty');
      group.setAttribute('role','group');
      group.setAttribute('aria-label',t.quantity + ' · ' + name);
      for (const [action, symbol, delta, label] of [['decrease','−',-step,t.decrease],['increase','+',step,t.increase]]) {
        const next = Number((q+delta).toPrecision(12));
        const control = button(symbol, action, 'step', label + ' · ' + name);
        control.disabled = next < min || next > max;
        control.dataset.key = item.key;
        control.dataset.next = next;
        group.append(control);
        if (action === 'decrease') group.append(el('span','num',q));
      }
      actions.append(group);
    } else actions.append(el('span','meta',t.quantity + ': ' + q));
    if (opt.remove && canEdit()) {
      const remove = button(t.remove,'remove','remove',t.remove + ' · ' + name);
      remove.dataset.key = item.key;
      actions.append(remove);
    }
    desc.append(actions);
    const sums = item.totals;
    const total = cost(sums,'line_total');
    const original = cost(sums,'line_subtotal');
    const amount = el('div','amount');
    amount.append(el('strong',null,money(total)));
    if (original > total) amount.append(el('del',null,money(original)));
    line.append(desc,amount);
    return line;
  }
  function coupons(cart, expanded) {
    if (!cfg.coupons) return;
    const wrap = el('div','coupons');
    for (const coupon of cart.coupons || []) {
      const applied = el('div','applied');
      applied.append(el('span',null,t.coupon + ' · ' + coupon.code));
      if (canEdit()) {
        const b = button(t.remove,'uncoupon','remove',t.remove + ' ' + coupon.code);
        b.dataset.code = coupon.code;
        applied.append(b);
      }
      wrap.append(applied);
    }
    if (canEdit()) {
      const details = el('details','promo');
      details.open = expanded;
      const form = el('form','promo-form');
      const input = el('input','input');
      input.name = 'code';
      input.autocomplete = 'off';
      input.placeholder = t.coupon;
      input.value = couponCode;
      input.required = true;
      input.maxLength = 100;
      input.setAttribute('aria-label', t.coupon);
      input.addEventListener('input', () => { couponCode = input.value; });
      const submit = el('button','apply',t.apply);
      submit.type = 'submit';
      form.append(input,submit);
      form.addEventListener('submit', event => {
        event.preventDefault();
        couponCode = input.value.trim();
        if (couponCode) run('apply-coupon',{code:couponCode});
      });
      details.append(el('summary',null,t.coupon),form);
      wrap.append(details);
    }
    if (wrap.childElementCount) body.append(wrap);
  }
  function totals(cart,money,hasErrors) {
    const v = cart.totals;
    const breakdown = el('div','sum');
    breakdown.classList.add('azmc-breakdown');
    const sum = el('div','sum');
    function add(group,label,value,cls='line') {
      const line = el('div',cls);
      line.append(el('span',null,label),el('span',null,value));
      group.append(line);
    }
    const tax = minor(v.total_tax ?? 0);
    const taxExtra = cfg.includeTax === false && tax !== 0;
    add(breakdown,taxExtra ? t.subtotalEx : t.subtotal,money(cost(v,'total_items')));
    const discount = v.total_discount == null ? 0 : cost(v,'total_discount');
    const fees = v.total_fees == null ? 0 : cost(v,'total_fees');
    if (discount) add(breakdown,t.discount,'−' + money(discount),'discount');
    if (fees) add(breakdown,t.fees,money(fees));
    const unknown = cart.needs_shipping && (!cart.has_calculated_shipping || v.total_shipping == null ||
      !cart.shipping_rates?.length || cart.shipping_rates.some(pack => !pack.shipping_rates?.some(rate => rate.selected)));
    if (opt.shipping && cart.needs_shipping) {
      if (unknown) add(sum,t.delivery,t.pending);
      else add(breakdown,t.delivery,money(cost(v,'total_shipping')));
    }
    if (taxExtra) add(breakdown,t.vat,money(tax),'tax');
    body.append(breakdown);
    add(sum,unknown ? t.estimated : t.total,money(v.total_price),'total');
    if (!taxExtra && opt.tax && tax) add(sum,t.tax,money(tax),'tax');
    footer.append(sum);
    if (hasErrors) {
      footer.append(cfg.cartPage ? button(t.backCart,'close','primary') : link(t.review,cfg.cart,'primary'));
    } else if (cfg.checkoutPage) footer.append(button(t.back,'close','primary'));
    else footer.append(link(t.pay,cfg.checkout,'primary'));
    const actions = el('div','links');
    if (!hasErrors && cfg.cartPage) actions.append(button(t.backCart,'close','secondary'));
    else if (!hasErrors && (opt.cartLink || !canEdit() || !opt.quantity || !opt.remove)) actions.append(link(!canEdit() ? t.edit : t.view,cfg.cart,'secondary'));
    if (opt.continue && !cfg.readOnly) actions.append(button(t.more,'close','secondary'));
    if (actions.childElementCount) footer.append(actions);
    if (t.note) footer.append(el('p','note',t.note));
  }
  function draw(cart, focus, applied = false) {
    if (!cart || !Array.isArray(cart.items) || !cart.totals || !Number.isFinite(cart.items_count) ||
        cart.items_count < 0 || (cart.errors != null && !Array.isArray(cart.errors))) throw new Error();
    const money = formatMoney(cart.totals);
    const top = body.scrollTop;
    const expanded = !applied && (body.querySelector('.azmc-promo')?.open || Boolean(couponCode && notice));
    const hasErrors = Boolean(cart.errors?.length);
    body.replaceChildren();
    footer.replaceChildren();
    if (!cart.items.length) {
      const empty = el('div','empty');
      empty.append(byId('empty-icon').content.cloneNode(true),el('h3',null,t.empty),el('p',null,t.intro),link(t.shop,cfg.shop,'primary'));
      body.append(empty);
      couponCode = '';
    } else {
      const list = el('ul','items');
      list.setAttribute('aria-label', t.customer);
      cart.items.forEach(item => list.append(row(item,money)));
      body.append(list);
      coupons(cart,expanded);
      if (opt.recommend && !cfg.readOnly && cart.cross_sells?.length) {
        const related = el('div','related');
        for (const item of cart.cross_sells.filter(p=>url(p.permalink) && p.is_in_stock !== false).slice(0,3)) {
          const a = link('',item.permalink,'suggest');
          const img = thumb(item);
          if (img) a.append(img);
          a.append(el('span',null,plain(item.name)),el('span',null,'→'));
          related.append(a);
        }
        if (related.childElementCount) {
          related.prepend(el('h3',null,t.related));
          body.append(related);
        }
      }
      totals(cart,money,hasErrors);
    }
    setCount(cart.items_count);
    const warnings = [];
    if (hasErrors) warnings.push(cart.errors.map(e=>plain(e?.message)).filter(Boolean).join(' ') || t.issue);
    if (cart.items.length && !cfg.readOnly && !nonce) warnings.push(t.limited);
    if (notice) warnings.push(notice);
    message(warnings.join(' '));
    body.scrollTop = top;
    if (panel.open && focus && !focus.isConnected) {
      const buttons = Array.from(body.querySelectorAll('button[data-key]'));
      const same = buttons.find(b =>
        b.dataset.key === focus.dataset.key && b.dataset.az === focus.dataset.az && !b.disabled);
      const other = buttons.find(b => b.dataset.key === focus.dataset.key && b.classList.contains('azmc-step') && !b.disabled);
      const field = expanded && focus.closest('.azmc-promo') && body.querySelector('.azmc-input');
      (same || other || field || panel.querySelector('.azmc-close')).focus({preventScroll:true});
      if (field && focus.classList.contains('azmc-input')) field.setSelectionRange(focus.selectionStart,focus.selectionEnd);
    }
  }
  function message(text) {
    error.textContent = text;
    error.hidden = !text;
  }
  function safeFailure() {
    body.replaceChildren();
    footer.replaceChildren();
    const fallback = el('div','empty');
    fallback.setAttribute('role','alert');
    fallback.append(el('p',null,t.failed),button(t.retry,'retry','secondary'),link(t.view,cfg.cart,'primary'));
    body.append(fallback);
    if (panel.open) fallback.querySelector('button').focus({preventScroll:true});
  }
  function endpoint(action) {
    const u = new URL(cfg.api,location.origin);
    if (u.origin !== location.origin) throw new Error();
    if (action) {
      if (u.searchParams.has('rest_route')) u.searchParams.set('rest_route',u.searchParams.get('rest_route').replace(/\/$/,'') + '/' + action);
      else u.pathname = u.pathname.replace(/\/$/,'') + '/' + action;
    }
    return u.href;
  }
  async function request(action, payload) {
    const controller = new AbortController();
    const timeout = setTimeout(()=>controller.abort(),14000);
    try {
      const options = {credentials:'same-origin',mode:'same-origin',cache:'no-store',signal:controller.signal,headers:{Accept:'application/json'}};
      if (action) {
        if (!nonce) throw new Error();
        options.method = 'POST';
        options.headers.Nonce = nonce;
        options.headers['Content-Type'] = 'application/json';
        options.body = JSON.stringify(payload);
      }
      const response = await fetch(endpoint(action),options);
      nonce = response.headers.get('Nonce') || '';
      const hash = cartHash();
      const result = await response.json();
      if (!response.ok) {
        const problem = new Error();
        if (['woocommerce_rest_invalid_nonce','woocommerce_rest_missing_nonce'].includes(result.code)) problem.notice = t.expired;
        else if (response.status < 500 && result.message) problem.notice = plain(result.message);
        throw problem;
      }
      seenHash = hash;
      return result;
    } finally { clearTimeout(timeout); }
  }
  function broadcast() {
    try { channel?.postMessage('changed'); } catch { channel = null; }
  }
  function notifyCartChange() {
    // An optional third-party listener must not turn a completed edit into a failed request.
    broadcast();
    try { window.jQuery?.(document.body).trigger('wc_fragment_refresh'); } catch { /* Optional fragments. */ }
    try {
      const data = window.wp?.data;
      if (data?.select?.('wc/store/cart')) data.dispatch('wc/store/cart')?.invalidateResolutionForStore?.();
    } catch { /* Optional Blocks store. */ }
  }
  async function run(action, payload) {
    if (busy) { if (!action) again = true; return; }
    if (action && !canEdit()) return;
    let changedNotice = false;
    if (action) {
      notice = '';
      if (dirty || sessionChanged()) {
        // A quantity is an absolute value. Don't overwrite a newer edit in another tab.
        clearTimeout(timer);
        action = undefined;
        notice = t.changed;
        changedNotice = true;
      }
    }
    busy = true;
    const focus = document.activeElement;
    clearTimeout(feedback);
    message('');
    status.textContent = action ? t.busy : t.loading;
    panel.setAttribute('aria-busy','true');
    body.inert = footer.inert = true;
    try {
      const cart = await request(action,payload);
      if (!changedNotice) notice = '';
      if (action === 'apply-coupon') couponCode = '';
      body.inert = footer.inert = false;
      draw(cart,focus,action === 'apply-coupon');
      dirty = false;
      if (action) notifyCartChange();
      status.textContent = action ? t.updated + ' · ' + quantity : '';
      feedback = setTimeout(()=>{status.textContent='';},2000);
    } catch (problem) {
      dirty = true;
      status.textContent = '';
      // Re-read after ambiguous writes. Never replay a mutation on timeout.
      if (action) {
        try {
          const fresh = await request();
          body.inert = footer.inert = false;
          notice = problem.notice || t.failed;
          draw(fresh,focus);
          dirty = false;
          broadcast();
        } catch { safeFailure(); }
      } else safeFailure();
    } finally {
      busy = false;
      body.inert = footer.inert = false;
      panel.removeAttribute('aria-busy');
      if (again) { again = false; run(); }
    }
  }
  function open() {
    if (panel.open) return;
    lastFocus = document.activeElement;
    panel.showModal();
    openButton.setAttribute('aria-expanded','true');
    document.documentElement.classList.add('azmc-locked');
    body.scrollTop = 0;
    footer.scrollTop = 0;
    notice = '';
    clearTimeout(timer);
    pendingOpen = false;
    if (!busy) run();
  }
  function refresh(added, changed = true) {
    if (changed) dirty = true;
    pendingOpen = pendingOpen || (added && cfg.auto);
    clearTimeout(timer);
    timer = setTimeout(() => {
      if (pendingOpen && !panel.open && !document.querySelector('dialog[open]')) {
        if (busy) again = true;
        open();
      } else run();
      pendingOpen = false;
    },120);
  }
  panel.addEventListener('close', () => {
    if (panel.open) return;
    notice = '';
    document.documentElement.classList.remove('azmc-locked');
    openButton.setAttribute('aria-expanded','false');
    if (lastFocus && lastFocus.isConnected) lastFocus.focus({preventScroll:true});
  });
  panel.addEventListener('click', event => {
    if (event.target === panel) {
      const r = panel.getBoundingClientRect();
      if (event.clientX < r.left || event.clientX > r.right) panel.close();
    }
    const b = event.target.closest('button[data-az]');
    if (!b) return;
    const {az,key,next,code} = b.dataset;
    if (az === 'close') panel.close();
    if (busy) return;
    if (az === 'retry') run();
    if (az === 'remove') run('remove-item',{key});
    if (az === 'increase' || az === 'decrease') run('update-item',{key,quantity:Number(next)});
    if (az === 'uncoupon') run('remove-coupon',{code});
  });
  openButton.addEventListener('click', e => {
    if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || e.button) return;
    e.preventDefault();
    open();
  });
  openButton.setAttribute('aria-haspopup','dialog');
  openButton.setAttribute('aria-controls','azmc');
  openButton.setAttribute('aria-expanded','false');
  const host = document.querySelector('.nav02_right_wrap') || (!document.querySelector('.azt-surface') && document.querySelector('.azt-bar'));
  if (host && opt.position === 'header') {
    host.append(openButton);
    openButton.classList.remove('azmc-floating');
  }
  document.querySelectorAll('.azom_mini_cart').forEach(old => old.remove());
  document.documentElement.classList.add('azmc-on');
  panel.dataset.ready = '1';
  setCount(cfg.count);
  if (window.jQuery) {
    window.jQuery(document.body).on('added_to_cart.azmc removed_from_cart.azmc updated_wc_div.azmc updated_cart_totals.azmc', e => {
      broadcast();
      refresh(e.type === 'added_to_cart');
    });
  }
  for (const name of ['wc-blocks_added_to_cart','wc-blocks_removed_from_cart','product-added-to-cart']) {
    document.body.addEventListener(name, () => { broadcast(); refresh(name !== 'wc-blocks_removed_from_cart'); });
  }
  try {
    channel = new BroadcastChannel('azom-mini-cart');
    channel.onmessage = () => {
      dirty = true;
      if (!document.hidden) refresh(false);
    };
  } catch { /* Refresh on focus for browsers without cross-tab messaging. */ }
  window.addEventListener('pageshow', event => { if (event.persisted) refresh(false); });
  function checkSession() {
    if (!document.hidden && (dirty || sessionChanged())) refresh(false);
  }
  window.addEventListener('focus', checkSession);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && (!channel || panel.open)) refresh(false, sessionChanged());
    else checkSession();
  });
  dirty = false;
  if (cfg.justAdded) { broadcast(); open(); }
  else if (!cfg.readOnly && sessionChanged()) refresh(false);
})();
