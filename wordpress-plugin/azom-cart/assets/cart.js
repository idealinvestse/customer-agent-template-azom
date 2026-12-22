(() => {
  'use strict';
  let cart = document.getElementById('azc');
  if (!cart || !window.fetch || !window.AbortController || !window.FormData || cart.dataset.ready) return;
  const find = selector => cart.querySelector(selector);
  const cookie = () => {
    try { return document.cookie.match(/(?:^|;\s*)woocommerce_cart_hash=([^;]+)/)?.[1] || ''; }
    catch { return null; }
  };
  let busy = false, failed = false, timer, observer, channel, seen = cookie();
  let checkoutRequested=false, refreshing=false;
  const pending=new Map();
  const status = text => { find('.azc-status').textContent = text; };

  function setup() {
    cart.dataset.ready = '1';
    observer?.disconnect();
    const sticky = find('.azc-mobile');
    const target = find('.azc-summary .azc-checkout');
    if (!sticky || !target || !window.IntersectionObserver) return;
    observer = new IntersectionObserver(([entry]) => {
      sticky.hidden = entry.intersectionRatio >= 0.75 || entry.boundingClientRect.top < 0 || failed;
    }, {threshold:[0,0.75]});
    observer.observe(target);
  }

  function focusAfter(previous, row, op, rejected) {
    const alert = find('.azc-feedback:not([hidden])');
    const match = Array.from(cart.querySelectorAll('[data-focus]')).find(el =>
      el.dataset.focus === previous && !el.disabled);
    const line = Array.from(cart.querySelectorAll('[data-line]')).find(el=>el.dataset.line===row);
    // At a quantity boundary, keep focus on a button instead of opening the mobile keyboard.
    const alternative = line?.querySelector('[data-step]:enabled') || line?.querySelector('.azc-delete');
    let next = match || alternative;
    if (op==='quantity' && !rejected) line?.classList.add('azc-updated');
    if (rejected) next = (op === 'apply' && find('#azc-code')) || alert;
    else if (op === 'remove') next = find('[data-focus=undo]') || alert;
    else if (op === 'apply' || op === 'uncoupon') next = find('summary') || alert;
    if (op === 'apply' && rejected && next?.closest('details')) next.closest('details').open = true;
    if (!next && op) next = find('h1');
    if (next) next.focus({preventScroll:!rejected && op!=='remove' && op!=='undo'});
    if ((rejected && op!=='apply') || op==='remove') alert?.scrollIntoView({block:'nearest'});
  }

  function notify() {
    // Mini-cart listens to the classic WooCommerce event and re-reads the same session.
    try {
      if (window.jQuery) {
        window.jQuery(document.body).trigger('updated_wc_div');
        // Azom Minikorg already broadcasts this event to the other tabs.
        if (document.querySelector('#azmc[data-ready="1"]')) return;
      }
    } catch { /* Optional listener. */ }
    try { channel?.postMessage('changed'); } catch { /* Cookie check on focus. */ }
  }

  function unavailable() {
    checkoutRequested=false;
    failed = true;
    const alert = find('.azc-failure');
    alert.hidden = false;
    cart.dataset.failed = '1';
    observer?.disconnect();
    if (find('.azc-mobile')) find('.azc-mobile').hidden=true;
    alert.focus();
    alert.scrollIntoView({block:'nearest'});
  }

  async function send(form) {
    if (busy || failed) return;
    clearTimeout(timer);
    const payload = form ? new FormData(form) : null;
    const op = payload?.get('azc_do') || '';
    const row = payload?.get('item_key');
    if (op==='quantity' || op==='remove') pending.delete(row);
    const previous = document.activeElement?.dataset.focus;
    const coupon = find('#azc-code')?.value || '';
    const expanded = find('.azc-coupon')?.open;
    const controller = new AbortController();
    const timeout = setTimeout(()=>controller.abort(),15000);
    busy = true;
    status(cart.dataset.busy);
    cart.setAttribute('aria-busy','true');
    for (const n of cart.querySelectorAll('input:not([type=hidden])')) n.readOnly = true;
    try {
      const url = new URL(cart.dataset.url, location.href);
      if (url.origin !== location.origin) throw new Error();
      const options = {headers:{'X-Azom-Cart':'1',Accept:'application/json'},cache:'no-store',
        credentials:'same-origin',mode:'same-origin',redirect:'error',signal:controller.signal};
      if (payload) { options.method='POST'; options.body=payload; }
      else url.searchParams.set('azc_read','1');
      const response = await fetch(url.href,options);
      if (!response.ok) throw new Error();
      const result = await response.json();
      const data = result.data;
      if (!result.success || !data?.html || (!data.rejected && op && data.action!==op)) throw new Error();
      const template = document.createElement('template');
      template.innerHTML = data.html;
      const next = template.content.firstElementChild;
      if (next?.id!=='azc' || !next.dataset.revision || next.querySelector('script')) throw new Error();
      cart.replaceWith(next);
      cart = next;
      if (data.rejected) {
        checkoutRequested=false;
        pending.clear();
      }
      // Forms are replaced after every response. Rebind the remaining edits
      // by the WooCommerce item key, using the new revision for each request.
      for (const [key,value] of pending) {
        const nextInput=Array.from(cart.querySelectorAll('[name=azc_qty]'))
          .find(n=>n.form.elements.item_key.value===key);
        if (!nextInput) { unavailable();return; }
        nextInput.value=value;
        nextInput.form.classList.add('azc-dirty');
      }
      seen = cookie();
      setup();
      if (find('.azc-coupon') && (op!=='apply' || data.rejected)) {
        if (expanded) find('.azc-coupon').open = true;
        find('#azc-code').value = coupon;
      }
      if (op==='apply' && data.rejected && find('#azc-code')) {
        const alerts=cart.querySelectorAll('.azc-feedback[role="alert"]:not([hidden])');
        if (alerts.length===1) {
          const error=alerts[0];
          error.id='azc-code-error';
          find('.azc-coupon').append(error);
          find('#azc-code').setAttribute('aria-invalid','true');
          find('#azc-code').setAttribute('aria-describedby',error.id);
        }
      }
      focusAfter(previous,row,op,data.rejected);
      if (op) notify();
      const message = find('.azc-feedback:not([hidden]) span')?.textContent || '';
      const price = find('.azc-total')?.innerText || find('.azc-empty h2')?.innerText || '';
      requestAnimationFrame(()=>status((message+' '+price).trim()));
    } catch {
      // A server-side write might have succeeded. Never resubmit it automatically.
      unavailable();
    } finally {
      clearTimeout(timeout);
      cart.removeAttribute('aria-busy');
      busy=false;
    }
    if (failed) return;
    if (pending.size) { focusPending();return; }
    if (refreshing) { refreshing=false;checkoutRequested=false;send(null);return; }
    if (checkoutRequested) {
      checkoutRequested=false;
      const link=find('.azc-summary .azc-checkout');
      if (link && !find('.azc-negative:not([hidden])')) location.assign(link.href);
    }
  }

  function focusPending() {
    if (busy) return;
    const key=pending.keys().next().value;
    const el=Array.from(cart.querySelectorAll('[name=azc_qty]')).find(n=>n.form.elements.item_key.value===key);
    if (!el || !el.reportValidity()) { checkoutRequested=false;return; }
    if (cart.dataset.auto==='1') send(el.form);
    else { checkoutRequested=false;el.form.querySelector('.azc-update').focus(); }
  }

  function edited(input, now) {
    const form=input.form;
    const key=form.elements.item_key.value;
    clearTimeout(timer);
    const changed = input.value !== input.defaultValue;
    if (changed) pending.set(key,input.value);
    else pending.delete(key);
    form.classList.toggle('azc-dirty',changed);
    for (const b of form.querySelectorAll('[data-step]')) {
      const q = Number((Number(input.value) + Number(input.step)*Number(b.dataset.step)).toPrecision(12));
      b.disabled = q < Number(input.min) || q > Number(input.max);
    }
    if (!pending.size) { reconcile();return; }
    if (cart.dataset.auto!=='1' || !input.validity.valid) return;
    timer=setTimeout(focusPending,now?200:650);
  }

  document.addEventListener('input',e=>{
    if (cart.contains(e.target) && e.target.name==='azc_qty' && !busy) edited(e.target,false);
  });
  document.addEventListener('submit',e=>{
    if (!cart.contains(e.target) || !e.target.elements.azc_do) return;
    e.preventDefault();
    if (busy || failed) return;
    if (pending.size && !['quantity','remove'].includes(e.target.elements.azc_do.value)) { focusPending(); return; }
    send(e.target);
  });
  document.addEventListener('click',e=>{
    const link=e.target.closest('a');
    const miniCheckout=link?.closest('#azmc') && link.href===find('.azc-checkout')?.href;
    if (!cart.contains(e.target) && !miniCheckout) return;
    const step=e.target.closest('button[data-step]');
    const checkout=miniCheckout || e.target.closest('.azc-checkout');
    if (checkout && !failed && (pending.size || busy)) {
      e.preventDefault();
      checkoutRequested=true;
      focusPending();
      return;
    }
    if ((busy || failed) && (step || checkout || e.target.closest('button'))) { e.preventDefault();return; }
    if (!step) return;
    const input=step.form.elements.azc_qty;
    try {
      if (step.dataset.step==='1') input.stepUp();
      else input.stepDown();
    } catch { return; }
    edited(input,true);
  });

  function reconcile() {
    if (!document.hidden && !failed && seen!==cookie()) {
      if (busy) refreshing=true;
      else if (!pending.size) send(null);
    }
  }
  window.addEventListener('pageshow',e=>{ if (e.persisted && !pending.size) send(null); });
  window.addEventListener('focus',reconcile);
  document.addEventListener('visibilitychange',reconcile);
  try {
    channel=new BroadcastChannel('azom-mini-cart');
    channel.onmessage=reconcile;
  } catch { /* Optional tab sync. */ }
  setup();
})();
