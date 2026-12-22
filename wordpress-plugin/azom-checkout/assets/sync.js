// Use WooCommerce's own refresh so the current address, shipping and gateway scripts stay in sync.
(function ($) {
  'use strict';
  const page = document.getElementById('azck');
  const notice = document.getElementById('azck-sync');
  const form = page?.querySelector('form.checkout');
  if (!$ || !notice || !form) return;
  const retry = notice.querySelector('button');
  const message = notice.querySelector('span');
  const body = $(document.body);
  const classic = page.classList.contains('azck-classic');
  function cookie() {
    try { return document.cookie.match(/(?:^|;\s*)woocommerce_cart_hash=([^;]+)/)?.[1] || ''; }
    catch { return ''; }
  }
  let seen = cookie();
  let dirty = false;
  let waiting = false;
  let timer;
  function show(state) {
    notice.hidden = false;
    message.textContent = notice.dataset[state];
    retry.hidden = state !== 'failed';
  }
  function failed() {
    if (!form.isConnected || form.classList.contains('processing')) return;
    clearTimeout(timer);
    waiting = false;
    dirty = true;
    show('failed');
  }
  function refresh() {
    if (!form.isConnected || form.classList.contains('processing') || waiting) return;
    waiting = true;
    dirty = false;
    show('updating');
    timer = setTimeout(failed, 18000);
    body.trigger('update_checkout');
  }
  function reconcile() {
    // Some embedded browsers keep a focused checkout marked as hidden.
    if ((!document.hidden || document.hasFocus()) && retry.hidden && (dirty || cookie() !== seen)) refresh();
  }
  function syncCount() {
    // The mini-cart skips background refreshes. Use Woo's returned count without
    // replacing its DOM nodes, making another request or broadcasting a new edit.
    const count = document.getElementById('azck-review-id')?.dataset.count;
    const badge = document.getElementById('azmc-count');
    const trigger = document.getElementById('azmc-open');
    if (!badge || !trigger || !count || !/^[1-9]\d*$/.test(count)) return;
    badge.textContent = count;
    badge.hidden = false;
    const label = trigger.getAttribute('aria-label');
    if (label) trigger.setAttribute('aria-label', label.replace(/\(\d+\)$/, '(' + count + ')'));
  }
  function changed() {
    dirty = true;
    reconcile();
  }
  retry.addEventListener('click', refresh);
  body.on('updated_checkout.azck', function (event, data) {
    if (!form.isConnected) {
      clearTimeout(timer);
      notice.hidden = true;
      const banner = document.getElementById('azck-availability');
      if (banner) banner.hidden = true;
      if (classic && banner?.dataset.emptyCart) window.location.replace(banner.dataset.emptyCart);
      return;
    }
    // WooCommerce can return HTTP 200 and fresh fragments alongside an error.
    // For ordinary notices it also sets result=failure, but has_errors=false.
    if (data?.has_errors === true ||
        (data?.result === 'failure' && typeof data.has_errors !== 'boolean')) {
      failed();
      return;
    }
    if (!data?.fragments || (classic && !data.fragments['#azck-review-id'])) return;
    seen = cookie();
    syncCount();
    if (waiting || !retry.hidden) {
      clearTimeout(timer);
      if (!retry.hidden) dirty = false;
      waiting = false;
      show('changed');
    }
    if (dirty) reconcile();
  });
  body.on('checkout_error.azck', reconcile);
  // Do not retry a purchase, including after a timeout. Allow the shopper to retry the review.
  $(document).on('ajaxError.azck', function (event, xhr, request) {
    if (!['abort', 'canceled'].includes(xhr.statusText)
        && /[?&]wc-ajax=update_order_review(?:&|$)/.test(request.url)) failed();
  });
  if (classic) {
    form.addEventListener('submit', event => {
      if (!waiting && !dirty && cookie() === seen) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      if (retry.hidden) refresh();
      notice.focus();
    }, true);
  }
  try {
    const channel = new BroadcastChannel('azom-mini-cart');
    channel.onmessage = event => { if (event.data === 'changed') changed(); };
  } catch { /* The cart cookie also detects changes when this tab regains focus. */ }
  window.addEventListener('pageshow', event => { if (event.persisted) changed(); });
  document.addEventListener('visibilitychange', reconcile);
  window.addEventListener('focus', reconcile);
})(window.jQuery);
