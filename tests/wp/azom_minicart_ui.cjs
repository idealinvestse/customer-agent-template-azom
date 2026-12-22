// Run with Node 20+, jsdom 26 and PHP 8.1+. Every response below is synthetic.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const {execFileSync} = require('node:child_process');
const {JSDOM} = require('jsdom');
const script = name => fs.readFileSync(path.join(__dirname, '../../wordpress-plugin/azom-minicart/assets', name + '.js'), 'utf8');
const markup = page => execFileSync(process.argv[2] || 'php', [path.join(__dirname, 'azom_minicart_smoke.php'), page], {encoding:'utf8'});
const customer = markup('shop');
const wait = (ms=0) => new Promise(resolve=>setTimeout(resolve,ms));
function dom(t, html) {
  const w = new JSDOM(html, {url:'https://shop.test/',runScripts:'outside-only',pretendToBeVisual:true}).window;
  t.after(()=>w.close());
  return w;
}
function sample(q=1) {
  return {
    items_count:q, items:q ? [{
      key:'radio', name:'AZOM &amp; Co', permalink:'/radio/', quantity:q,
      quantity_limits:{minimum:1, maximum:5, multiple_of:1, editable:true},
      totals:{line_subtotal:8000*q, line_total:8000*q, line_subtotal_tax:2000*q, line_total_tax:2000*q}
    }] : [],
    coupons:[], errors:[], totals:{currency_code:'DKK', currency_minor_unit:2, total_items:8000*q,
      total_items_tax:2000*q, total_tax:2000*q, total_price:10000*q}
  };
}
const result = (data, status=200, nonce='test')=>({
  ok:status===200,status,headers:{get:k=>k==='Nonce'?nonce:null},json:async()=>data
});
async function open(t,{data=sample(),config={},reply}={}) {
  const w = dom(t,'<nav class="nav02_right_wrap"><span class="azom_mini_cart"></span></nav>'+customer);
  const $ = sel=>w.document.querySelector(sel);
  const cfg = $('#azmc-data');
  cfg.textContent=JSON.stringify({...JSON.parse(cfg.textContent),...config});
  w.AbortController=AbortController;
  w.HTMLDialogElement.prototype.showModal=function(){this.open=true;};
  w.HTMLDialogElement.prototype.close=function(){this.open=false;this.dispatchEvent(new w.Event('close'));};
  w.BroadcastChannel = class { postMessage(){} };
  const calls=[];
  w.fetch=async (url, opts)=>{
    const call={action:new URL(url).pathname.split('/').pop(),method:opts.method||'GET',body:opts.body&&JSON.parse(opts.body)};
    calls.push(call);
    return reply ? reply(call,calls.length) : result(data);
  };
  w.eval(script('cart'));
  $('#azmc-open').click();
  await wait();
  assert($('#azmc').open);
  return {w,$,calls};
}

test('confirmed product colours have a short label, and unrelated metadata is preserved',async t=>{
  for (const [lang,label] of [['da','Farve'],['nb','Farge']]) {
    const data=sample();
    data.items[0].variation=[
      {attribute:'*Vælg farve:',raw_attribute:'attribute_vaelg-farve',value:'Grå/hvid'},
      {attribute:'Med lys:',value:'Ja'},
      {attribute:'Farve på kabel',value:'Blå'}
    ];
    data.items[0].item_data=[
      {key:'Model',value:'Q5 (2010–2016)'},{key:'Privat',value:'Skjult',hidden:true}
    ];
    const {w,calls}=await open(t,{data,config:{lang}});
    const metadata=[...w.document.querySelectorAll('.azmc-description .azmc-meta')];
    assert.deepEqual(metadata.map(node=>node.textContent),[
      label+': Grå/hvid','Med lys: Ja','Farve på kabel: Blå','Model: Q5 (2010–2016)'
    ]);
    assert.equal(calls.length,1);
    assert.equal(calls[0].method,'GET');
    assert.equal(data.items[0].variation[0].attribute,'*Vælg farve:');
  }
});

test('Woo validation errors route to cart review and keep editing available',async t=>{
  const data=sample();data.errors=[{message:'Ingen <strong>flere</strong> på lager'}];
  const {$}=await open(t,{data});
  assert.match($('#azmc-error').textContent,/Ingen flere på lager/);
  assert(!$('#azmc a[href$="/checkout/"]'));
  assert.equal($('#azmc-foot .azmc-primary').pathname,'/cart/');
  assert($('[data-az=remove]'));
});

test('hidden coupon codes never disclose the code, discount stays visible',async t=>{
  const data=sample();data.coupons=[{code:'promo123'}];
  Object.assign(data.totals,{total_discount:800,total_discount_tax:200,total_price:9000});
  const {$}=await open(t,{data,config:{coupons:false}});
  assert(!$('#azmc').textContent.includes('promo123'));
  assert(!$('.azmc-input'));
  assert.match($('.azmc-discount').textContent,/10,00/);
});

test('the cart uses the shop tax display and the server total',async t=>{
  const {$}=await open(t,{config:{includeTax:false}});
  assert.match($('.azmc-amount').textContent,/80,00/);
  assert.match($('.azmc-tax').textContent,/Moms.*20,00/);
  assert.match($('.azmc-total').textContent,/100,00/);
});

test('a missing write nonce still allows cart review, without broken edit controls',async t=>{
  const {$}=await open(t,{reply:()=>result(sample(),200,null)});
  assert(!$('[data-az=increase]') && !$('.azmc-input') && !$('.azmc-remove'));
  assert($('#azmc a[href$="/cart/"]'));
  assert(!$('#azmc-error').hidden);
});

test('a different Woo session hash prevents an outdated quantity write',async t=>{
  const {w,$,calls}=await open(t,{reply:(_,n)=>result(sample(n===1?1:4))});
  w.document.cookie='woocommerce_cart_hash=other; path=/';
  $('[data-az=increase]').click();
  await wait(180);
  assert(!calls.some(c=>c.method==='POST'));
  assert.equal($('#azmc-count').textContent,'4');
  assert(!$('#azmc-error').hidden);
});

test('a normal full page add in a second tab updates a closed cart even with BroadcastChannel',async t=>{
  const {w,$}=await open(t,{reply:(_,n)=>result(sample(n))});
  $('.azmc-close').click();
  w.document.cookie='woocommerce_cart_hash=second; path=/';
  w.document.dispatchEvent(new w.Event('visibilitychange'));
  await wait(180);
  assert.equal($('#azmc-count').textContent,'2');
  assert(!$('#azmc').open);
});

test('returning from another app with the same cart allows an immediate edit',async t=>{
  const {w,$,calls}=await open(t);
  w.document.dispatchEvent(new w.Event('visibilitychange'));
  $('[data-az=increase]').click();
  await wait();
  assert.equal(calls[1].method,'POST');
  assert.equal(calls[1].body.quantity,2);
});

test('a malformed price never reaches checkout or displays NaN',async t=>{
  const data=sample();delete data.totals.total_price;
  const {$}=await open(t,{data});
  assert(!$('#azmc').textContent.includes('NaN'));
  assert(!$('#azmc a[href$="/checkout/"]'));
  assert($('[data-az=retry]'));
});

test('paired Woo and theme add events only trigger one refresh',async t=>{
  const {w,$,calls}=await open(t);
  $('.azmc-close').click();
  w.document.body.dispatchEvent(new w.Event('product-added-to-cart'));
  w.document.body.dispatchEvent(new w.Event('wc-blocks_added_to_cart'));
  await wait(180);
  assert.equal(calls.length,2);
  assert($('#azmc').open);
});

test('a rejected coupon stays editable and cart validation is not hidden by the rejection',async t=>{
  const {$}=await open(t,{reply:(call,n)=>{
    if(call.method==='POST')return result({message:'Ukendt kode'},400);
    const data=sample();
    if(n>1)data.errors=[{message:'Ingen på lager'}];
    return result(data);
  }});
  $('.azmc-promo').open=true;
  $('.azmc-input').value='ABC';
  $('.azmc-apply').click();
  await wait();
  assert($('.azmc-promo').open);
  assert.equal($('.azmc-input').value,'ABC');
  assert.match($('#azmc-error').textContent,/Ingen på lager/);
  assert.match($('#azmc-error').textContent,/Ukendt kode/);
  assert(!$('#azmc a[href$="/checkout/"]'));
});

test('checkout does not allow mutation and a partial shipping quote is an estimate',async t=>{
  const data=sample();
  data.needs_shipping=data.has_calculated_shipping=true;
  data.shipping_rates=[{shipping_rates:[{selected:true}]},{shipping_rates:[]}];
  data.totals.total_shipping='0';
  const {$}=await open(t,{data,config:{readOnly:true,checkoutPage:true}});
  assert(!$('.azmc-step') && !$('.azmc-remove') && !$('.azmc-input'));
  assert.equal($('.azmc-primary').dataset.az,'close');
  assert.equal($('.azmc-secondary').pathname,'/cart/');
  assert.match($('.azmc-total').textContent,/Foreløbig total/);
  assert.match($('#azmc-foot').textContent,/Beregnes ved betaling/);
});

test('expired write permission leads to one re-read and a localized prompt, not a second write',async t=>{
  const {$,calls}=await open(t,{reply:c=>c.method==='POST' ?
    result({code:'woocommerce_rest_invalid_nonce',message:'Nonce is invalid.'},403) : result(sample())});
  $('[data-az=remove]').click();
  await wait();
  assert.deepEqual(calls.map(c=>c.method),['GET','POST','GET']);
  assert.match($('#azmc-error').textContent,/Prøv ændringen igen/);
  assert.equal($('#azmc-count').textContent,'1');
});

test('a single ambiguous write is reconciled, never replayed',async t=>{
  const {$,calls}=await open(t,{reply:(c,n)=>{
    if(c.method==='POST')throw Error('offline');
    return result(sample(n===1?1:2));
  }});
  const increase=$('[data-az=increase]');
  increase.click();increase.click();await wait();
  assert.deepEqual(calls.map(c=>c.method),['GET','POST','GET']);
  assert.equal($('#azmc-count').textContent,'2');
  assert(!$('#azmc-error').hidden);
});

test('keyboard focus and empty coupon field survive a refresh',async t=>{
  const {w,$}=await open(t);
  $('.azmc-promo').open=true;$('.azmc-input').focus();
  w.document.body.dispatchEvent(new w.Event('wc-blocks_removed_from_cart'));
  await wait(180);
  assert($('.azmc-promo').open);
  assert.equal(w.document.activeElement,$('.azmc-input'));
});

test('the admin preview respects Woo settings and localizes labels',t=>{
  const w=dom(t,markup('admin'));
  w.eval(script('admin'));
  const $=sel=>w.document.querySelector(sel);
  const lang=$('select[name="azmc[lang]"]');
  lang.value='nb';lang.dispatchEvent(new w.Event('change',{bubbles:true}));
  assert.equal($('[data-label="title"]').textContent,'Handlekurv');
  assert($('#azmc-unsaved').textContent);
  assert($('[data-choice="tax"]').hidden && $('[data-choice="coupon"]').hidden);
});
