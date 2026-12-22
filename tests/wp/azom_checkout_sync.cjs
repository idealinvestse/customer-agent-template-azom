// Run an isolated browser document and simulate Woo's review events. No checkout requests.
const {JSDOM} = require('jsdom');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const assert = require('node:assert/strict');
const script = readFileSync(join(__dirname, '../../wordpress-plugin/azom-checkout/assets/sync.js'), 'utf8');

function checkout(embedded = false) {
  const {window} = new JSDOM(
    '<a id="azmc-open" aria-label="Kurv (2)"><span id="azmc-count">2</span></a>' +
    '<main id="azck" class="' + (embedded ? 'azck-kco' : 'azck-classic') + '">' +
    '<input type="hidden" id="azck-review-id" data-count="1">' +
    '<div id="azck-sync" hidden tabindex="-1" data-updating="loading" data-failed="retry" data-changed="updated">' +
    '<span></span><button hidden>Retry</button></div><form class="checkout"></form></main>',
    {url:'https://store.test/checkout/', runScripts:'outside-only', pretendToBeVisual:true});
  const events = {}, calls = [];
  let channel;
  window.BroadcastChannel = class {
    constructor(name) { assert.equal(name,'azom-mini-cart'); channel = this; }
  };
  window.jQuery = () => ({
    on(name, callback) { events[name.split('.')[0]]=callback; },
    trigger(name) { assert.equal(name,'update_checkout'); calls.push(name); }
  });
  const doc = window.document;
  const form = doc.querySelector('form');
  const retry = doc.querySelector('button');
  window.eval(script);
  return {
    window, doc, events, calls, form, retry,
    submit: () => form.dispatchEvent(new window.Event('submit',{cancelable:true})),
    change: () => channel.onmessage({data:'changed'}),
    reviewed: () => events.updated_checkout({}, {fragments:{'#azck-review-id':'current'}}),
    message: () => doc.querySelector('#azck-sync span').textContent
  };
}

const c = checkout();
assert.equal(c.submit(),true);
Object.defineProperty(c.doc,'hidden',{value:true});
c.doc.hasFocus=()=>true;
c.change();
assert.equal(c.message(),'loading');
assert.equal(c.submit(),false);
c.reviewed();
assert.equal(c.message(),'updated');
assert.equal(c.doc.getElementById('azmc-count').textContent,'1');
assert.equal(c.doc.getElementById('azmc-open').getAttribute('aria-label'),'Kurv (1)');
assert.equal(c.submit(),true);
assert.equal(c.calls.length,1);
for (const statusText of ['abort','canceled']) {
  c.events.ajaxError({}, {statusText}, {url:'/?wc-ajax=update_order_review'});
}
c.events.ajaxError({}, {statusText:'error'}, {url:'/?wc-ajax=checkout'});
assert(c.retry.hidden);
c.events.ajaxError({}, {statusText:'error'}, {url:'/?wc-ajax=update_order_review'});
assert(!c.retry.hidden);
assert.equal(c.submit(),false);
assert.equal(c.calls.length,1);
c.retry.click();
assert.equal(c.calls.length,2);
c.reviewed();
assert.equal(c.submit(),true);
c.doc.cookie='woocommerce_cart_hash=changed; path=/';
assert.equal(c.submit(),false);
c.reviewed();
assert.equal(c.submit(),true);
c.form.classList.add('processing');
c.change();
assert.equal(c.calls.length,3);
c.form.classList.remove('processing');
c.events.checkout_error();
assert.equal(c.calls.length,4);
c.reviewed();
c.doc.hasFocus=()=>false;
c.change();
assert.equal(c.calls.length,4);
c.doc.hasFocus=()=>true;
c.window.dispatchEvent(new c.window.Event('focus'));
assert.equal(c.calls.length,5);
c.reviewed();
c.window.dispatchEvent(new c.window.PageTransitionEvent('pageshow',{persisted:true}));
assert.equal(c.calls.length,6);
c.reviewed();
c.window.close();

const failure = {result:'failure',has_errors:true,messages:'shipping failed',fragments:{'#azck-review-id':'replaced'}};
const retryCase = checkout();
retryCase.change();
for (const error of [failure,{...failure,has_errors:undefined}]) {
  retryCase.events.updated_checkout({},error);
  assert.equal(retryCase.message(),'retry');
  assert.equal(retryCase.retry.hidden,false);
  assert.equal(retryCase.submit(),false);
  retryCase.retry.click();
}
assert.equal(retryCase.calls.length,3);
retryCase.events.updated_checkout({},{...failure,has_errors:false,messages:'info'});
assert.equal(retryCase.message(),'updated');
assert.equal(retryCase.submit(),true);
retryCase.window.close();

const kco = checkout(true);
kco.change();
assert.equal(kco.calls.length,1);
kco.events.updated_checkout({},failure);
assert.equal(kco.submit(),true); // The embedded provider owns submission.
kco.window.close();
