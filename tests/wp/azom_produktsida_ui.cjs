// Real product.js in a synthetic DOM. No network, WordPress session or checkout.
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const {JSDOM} = require('jsdom');
const source = fs.readFileSync(path.resolve(__dirname, '../../wordpress-plugin/azom-produktsida/assets/product.js'), 'utf8');
const format = {decimals:2,thousand:'.',decimal:',',currency:'kr.',format:'%2$s %1$s'};

function page({language='da', preview=false, variation=false, sheets=false, saved=null, manual=false,
    mobile=false, direct=true, autoCancel=true, quantityTotal=true, productField='', review=false,
    initializing=false, dialogSupport=true, bundleLabel=true, filters=false, viewer=false, picker=false, standalone=false,
    mobileImage=false}={}) {
    const dom = new JSDOM(
        '<article id="azp-product" lang="'+language+'" data-steps="1" data-preview="'+Number(preview)+'">'+
        '<div class="azp-gallery"><div class="azp-photo"><img class="azp-main-img" alt="Radio">'+
        '<a href="/big" class="azp-zoom"></a></div><div class="azp-thumbs">'+
        '<a data-photo="/a" data-alt="Radio" href="/big"></a><a data-photo="/b" data-alt="Bag" href="/back"></a></div>'+
        '<span class="azp-count"></span><button data-turn="1"></button></div>'+
        '<div class="azp-price">1.000,00 kr.</div><div class="azp-native"><form id="f" data-azp-fast="quick">'+
        '<input type="number" min="1" max="4" name="quantity" value="1">'+
        (variation?'<input type="hidden" name="variation_id" value="0"><input type="radio" name="attribute_colour" value="Sort" checked>'+
            '<select name="attribute_colour"><option value="Sort" selected>Sort</option></select>':'')+
        '<button class="single_add_to_cart_button" type="submit" name="add-to-cart" value="1">Add</button></form></div>'+
        '<div class="azp-option-hint"></div><button class="azp-fast"></button><span class="azp-count-chosen"></span>'+
        '<div class="azp-quantity-total" hidden data-format=\''+JSON.stringify(format)+'\' data-base="1000"><span></span><strong></strong></div>'+
        '<label class="azp-choice"><input type="checkbox" name="azp_extras[]" form="f" data-price="225.5" value="99"></label>'+
        '<label class="azp-choice"><input type="checkbox" name="azp_extras[]" form="f" data-price="329" value="101"></label>'+
        '<div class="azp-together" data-format=\''+JSON.stringify(format)+'\' data-base="1000" hidden>'+
        '<div class="azp-estimate"><strong></strong></div><button class="azp-order"></button><a class="azp-choose-option"></a></div>'+
        '<div class="azp-sticky" hidden><strong>1.000,00 kr.</strong></div>'+
        '<div class="azp-models" hidden><input><button class="azp-clear"></button><p role="status"></p><a hidden></a></div>'+
        '<ul><li>Volkswagen Golf 2008–2016</li><li>Škoda Scala 2019 til 2026</li><li>OBS: adapter</li></ul>'+
        '<div><a class="azp-film" data-film="123456789ab" href="https://youtube.com/watch?v=123456789ab">'+
        '<span></span><span>Film<small>YouTube</small></span></a></div>'+
        '<div class="wiser_review"><span class="Wsrspfapp-review-count">(20 Reviews)</span>'+
        '<span class="WsNudge-rev-item-verify">Verifisert</span><p>Verifisert</p></div></article>',
        {url:'https://store.invalid/demo/',runScripts:'outside-only'}
    );
    const w=dom.window, d=w.document, q=s=>d.querySelector(s), all=s=>[...d.querySelectorAll(s)];
    const add=q('.single_add_to_cart_button');
    const events=new Map();
    w.jQuery = () => ({on(names, callback) {
        for(const name of names.split(' ')) events.set(name, callback);
        return this;
    }});
    w.requestAnimationFrame = fn => fn();
    w.IntersectionObserver = class {observe() {}};
    const position={top:-90,bottom:-20};
    add.getBoundingClientRect=()=>position;
    if (!quantityTotal) q('.azp-quantity-total').remove();
    const submissions=[];
    q('#f').addEventListener('submit',e=>{
        if (autoCancel) e.preventDefault();
        submissions.push(new w.FormData(q('#f'), e.submitter));
    });
    if (sheets || mobile) {
        w.HTMLDialogElement.prototype.showModal=function(){this.open=true;};
        w.HTMLDialogElement.prototype.close=function(){this.open=false;this.dispatchEvent(new w.Event('close'));};
        const controls='<button class="azp-sheet-close"></button><div class="azp-sheet-body"></div>';
        const models=q('.azp-models');
        models.before(Object.assign(d.createElement('h3'),{id:'azp-part-cars'}));
        models.nextElementSibling.insertAdjacentHTML('beforeend','<li>VW Caddy 2003-2020 (Fra 2017 og nyere) <a class="azp-cable" href="#azp-extra-99">52-pin</a></li>');
        models.nextElementSibling.insertAdjacentHTML('beforeend','<li>Ford Transit 2005+</li>');
        if (manual) models.nextElementSibling.insertAdjacentHTML('beforeend',
            '<li id="manual">Peugeot 307 (kontakt os før køb) <a class="azp-year-help" href="/contact/">Kontrollér årgang</a></li>');
        q('article').insertAdjacentHTML('beforeend','<a class="azp-fit" href="#azp-part-cars" data-sheet="fit">View</a>'+
            '<a class="azp-second-fit" href="#azp-part-cars" data-sheet="fit">View</a>'+
            '<dialog id="fit" class="azp-sheet">'+controls+'<div class="azp-fit-rows"></div></dialog>');
        q('.azp-together').insertAdjacentHTML('afterbegin','<div class="azp-breakdown" data-product="Radio" data-remove="Fjern"><ul></ul></div>');
        q('.azp-sticky').insertAdjacentHTML('beforeend','<a href="#azp-buy" data-selection="Valg">Køb</a>');
        for(const label of all('.azp-choice')) {
            const id=label.querySelector('input').value;
            const row=d.createElement('div');
            row.className='azp-item';
            row.id='azp-extra-'+id;
            label.before(row);
            row.innerHTML='<a class="azp-extra-info" href="/product/" data-sheet="q'+id+'"><strong>Extra '+id+'</strong></a>'+
                '<dialog class="azp-sheet" id="q'+id+'">'+controls+'<img data-photo="/extra.jpg">'+
                '<button class="azp-toggle-extra" data-choose="Vælg" data-remove="Fjern"><span></span></button></dialog>';
            row.append(label);
        }
    }
    if (mobile) {
        w.innerWidth=390;
        w.innerHeight=844;
        q('.azp-native').id='azp-buy';
        q('.azp-native').tabIndex=-1;
        q('.azp-native').scrollIntoView=()=>{};
        if (productField) {
            Object.assign(q('.azp-native').dataset,{colour:'Vælg farve',model:'Vælg model'});
            const form=q('.azp-native form');
            form.insertAdjacentHTML('afterbegin','<div class="wapf-field-container"><select class="wapf-input" data-azp-kind="'+productField+'" required name="wapf[field_abc]">'+
                '<option value="">Vælg</option><option value="a">Sort</option><option value="b">Grå/hvid</option></select>'+
                '<div class="azp-field-options"><button type="button" role="radio" data-value="a">Sort</button>'+
                '<button type="button" role="radio" data-value="b">Grå/hvid</button></div></div><p class="azp-field-hint" hidden></p>');
            q('.wapf-field-container').scrollIntoView=()=>{};
            if (productField==='model') q('.azp-field-options').remove();
        }
        q('.azp-native').insertAdjacentHTML('beforebegin','<span class="azp-feedback" data-pending="Lægger i kurven…"></span>');
        q('.azp-gallery').dataset.tapZoom='';
        q('.azp-photo').insertAdjacentHTML('beforeend','<button class="azp-gallery-toggle" aria-expanded="false"><span></span></button>');
        q('.azp-gallery').insertAdjacentHTML('beforeend','<dialog class="azp-dialog"><button class="azp-dismiss"></button><img alt=""></dialog>');
        q('.azp-thumbs a').dataset.srcset='/a-400.jpg 400w, /a-800.jpg 800w';
        const dock=q('.azp-sticky');
        Object.assign(dock.dataset,{cart:'Læg i kurv',bundle:'Læg valgte i kurv',colour:'Vælg farve',
            options:'Vælg variant',amount:'Tjek antal',early:'1',direct:String(Number(direct))});
        dock.innerHTML='<span id="azp-dock-product">Demo radio</span><div class="azp-dock-total"><strong></strong><a class="azp-dock-review" hidden></a>'+
            '<small hidden></small></div><a href="#azp-buy" data-selection="Dit valg">Gå til køb</a>'+
            (direct?'<button type="button" class="azp-dock-buy" hidden></button>':'');
        if (variation) {
            const radio=q('input[type=radio]');
            radio.insertAdjacentHTML('beforebegin','<div class="variations-2"><div class="variation-title">Farve</div><div class="values"></div></div>');
            q('.values').append(radio);
            if (initializing) {
                radio.checked=false;
                radio.disabled=true;
                q('.azp-option-hint').dataset.loading='Henter valgmuligheder…';
            }
        }
    }
    if (review) {
        add.textContent='Læg i kurv';
        q('.azp-count-chosen').outerHTML='<a class="azp-count-chosen" href="#azp-combination" data-caption="Dit valg" data-bundle-label="Læg valgte i kurv"></a>';
        q('article').insertAdjacentHTML('beforeend','<dialog id="azp-selection" class="azp-sheet azp-selection"><button class="azp-sheet-close"></button>'+
            '<div class="azp-sheet-body"><div class="azp-review-main"><span></span><strong></strong></div>'+
            '<div class="azp-adjust"><div class="azp-stepper"><button></button><span></span><button></button></div><button class="azp-edit"></button></div>'+
            '<ul class="azp-lines"></ul><p class="azp-camera-note" hidden></p></div>'+
            '<div class="azp-restore" hidden><span data-removed="Fjernet"></span><button></button></div>'+
            '<div class="azp-review-price"><strong></strong></div><button class="azp-review-action" data-cart="Læg i kurv" data-bundle="Læg valgte i kurv"><span></span></button></dialog>');
        for (const row of all('.azp-item')) {
            row.dataset.camera='';
            const sheet=row.querySelector('dialog');
            sheet.classList.add('azp-quick');
            sheet.insertAdjacentHTML('beforeend','<div class="azp-prospect" data-with="Med" data-without="Uden" hidden><span></span><strong></strong></div>');
        }
        q('#azp-extra-101').insertAdjacentHTML('afterend','<div class="azp-camera-hint" hidden><p class="azp-camera-note"></p></div>');
        w.HTMLElement.prototype.scrollIntoView=()=>{};
    }
    if (filters) {
        q('.azp-item').insertAdjacentHTML('beforebegin','<div class="azp-filters">'+
            ['all','media','camera','equipment'].map(k=>'<button data-filter="'+k+'" aria-pressed="'+(k==='all')+'">'+k+'</button>').join('')+
            '</div><div class="azp-filter-info" hidden><span role="status"></span><button>Vis alle</button></div><div id="azp-items"></div>');
        const rows=all('.azp-item');
        rows[0].dataset.group='equipment';
        rows[1].dataset.group='media';
        for (const row of rows) {
            delete row.dataset.camera;
            q('#azp-items').append(row);
        }
        q('#azp-items').insertAdjacentHTML('beforeend','<div class="azp-item" id="azp-extra-104" data-group="camera"></div>');
        q('article').insertAdjacentHTML('beforeend','<a class="extras-link" href="#azp-extras">Extras</a>');
        q('article').insertAdjacentHTML('beforeend','<a class="azp-inline" href="#azp-extra-101" data-sheet="q101">DAB+ · tilvalg</a>'+
            '<a class="azp-inline" href="/product/" data-sheet="q101" aria-label="DAB+ · 329 kr.">329 kr.</a>');
    }
    if (mobileImage) {
        const image=q('.azp-main-img');
        image.insertAdjacentHTML('beforebegin','<picture class="azp-responsive">'+
            '<source type="image/webp" media="(max-width: 900px)" srcset="/uploads/azom-produktsida/first.webp 400w"></picture>');
        q('.azp-responsive').append(image);
        Object.defineProperty(image,'complete',{value:false});
    }
    if (viewer) {
        for (const link of all('.azp-thumbs a')) link.innerHTML='<img alt="">';
        q('.azp-dialog').innerHTML='<div class="azp-view-head"><span></span><button class="azp-dismiss"></button></div>'+
            '<div class="azp-canvas"><img alt=""></div><div id="azp-view-help" data-move="Move">Zoom</div>'+
            '<button data-scale="1"></button><button data-scale="2"></button><button data-scale="3"></button><div class="azp-filmstrip"></div>';
        const image=q('.azp-canvas img');
        Object.defineProperties(image,{naturalWidth:{value:1600},naturalHeight:{value:900},complete:{value:true},
            offsetWidth:{get(){return parseInt(image.style.width)||360;}},offsetHeight:{get(){return parseInt(image.style.height)||203;}}});
        Object.defineProperties(q('.azp-canvas'),{clientWidth:{value:360},clientHeight:{value:300},scrollWidth:{value:360},scrollHeight:{value:300}});
        image.getBoundingClientRect=()=>({left:10,top:50,width:360,height:203});
    }
    if (picker) {
        const values=variation?['Sort','Grå/hvid']:['a','b'];
        if (variation) {
            q('.values').innerHTML=values.map(v=>'<label class="variation">'+v+'<input type="radio" name="attribute_colour" value="'+v+'"></label>').join('');
            q('select[name=attribute_colour]').remove();
        }
        q('.azp-choose-option').href='#azp-buy';
        q('.azp-edit').textContent='Skift valg';
        q('.azp-review-main').insertAdjacentHTML('afterend','<div class="azp-picker" hidden><strong id="azp-picker-title">Vælg farve</strong>'+
            '<button data-value="'+values[0]+'">Sort</button><button data-value="'+values[1]+'">Grå/hvid</button><small hidden></small></div>');
        Object.assign(q('#azp-selection').dataset,{format:JSON.stringify(format),base:'1000',product:'Demo radio'});
        if (standalone) {
            for (const el of all('.azp-item,.azp-together,.azp-count-chosen,.azp-quantity-total')) el.remove();
        }
    }
    if (saved) {
        q('#f').id='azp-form-123';
        for(const e of all('[form=f]')) e.setAttribute('form','azp-form-123');
        if (!saved.off) q('.azp-models').dataset.findSaved='Find min bil';
        w.azomBilfinderProduct={product:{id:123,salgsstop:!!saved.stop,isUniversal:!!saved.universal,
            fitments:[{brand_name:'Volkswagen',model:'Caddy',periods:[[2003,2020]],check:!!saved.check}]}};
        const banner=d.createElement('div');
        banner.className='azf-product-check';
        banner.innerHTML='<div class="azf-product-check-top"><span></span></div>'+
            '<div class="azf-product-check-links"><button id="azf-clear-saved">Clear saved</button></div>';
        banner.querySelector('span').textContent=saved.label || 'Volkswagen Caddy (2018) 2003–2020';
        if (saved.mismatch) banner.querySelector('button').insertAdjacentHTML('beforebegin','<a href="/?bil_maerke=vw">Other</a>');
        banner.querySelector('button').addEventListener('click',()=>banner.remove());
        q('.azp-native').prepend(banner);
    }
    if (!dialogSupport) w.HTMLDialogElement.prototype.showModal=undefined;
    if (!bundleLabel) q('.azp-count-chosen').removeAttribute('data-bundle-label');
    w.eval(source);
    function input(s,value) {
        q(s).value=value;
        q(s).dispatchEvent(new w.Event('input',{bubbles:true}));
    }
    function move(top) {
        Object.assign(position,{top,bottom:top+52});
        w.dispatchEvent(new w.Event('scroll'));
    }
    return {w,d,q,all,add,submissions,input,events,move};
}

{
    const {w,d,q,all,submissions,input}=page();
    assert.ok(q('.is-ready'));
    assert.equal(q('.azp-sticky').hidden,false);
    assert.ok(q('.azp-together').hidden);
    assert.equal(all('.azp-choice :checked').length,0);
    q('[data-turn]').click();
    assert.equal(q('.azp-main-img').alt,'Bag');
    assert.equal(q('.azp-zoom').pathname,'/back');
    q('.azp-gallery').dispatchEvent(new w.KeyboardEvent('keydown',{key:'ArrowRight'}));
    assert.equal(q('.azp-count').textContent,'1 / 2');
    q('.azp-choice input').click();
    q('.azp-qty button:last-child').click();
    assert.equal(q('.azp-estimate strong').textContent,'2.225,50 kr.');
    all('.azp-choice input')[1].click();
    assert.equal(q('.azp-sticky strong').textContent,'2.554,50 kr.');
    q('.azp-order').click();
    assert.equal(submissions.length,1);
    assert.deepEqual(submissions[0].getAll('azp_extras[]'),['99','101']);
    assert.equal(submissions[0].get('quantity'),'2');
    assert.equal(submissions[0].get('azp_fast'),null);
    q('.azp-fast').click();
    assert.equal(submissions[1].get('azp_fast'),'quick');
    assert.equal(q('[name=azp_fast]'),null);
    input('[name=quantity]','0');
    q('.azp-order').click();
    assert.equal(submissions.length,2);
    assert.ok(q('.azp-estimate').hidden);
    assert.match(q('.azp-choose-option').textContent,/Tjek antal/);
    all('.azp-choice input').forEach(e=>e.click());
    assert.ok(q('.azp-together').hidden);
    assert.equal(q('.azp-sticky strong').textContent,'1.000,00 kr.');
    input('[name=quantity]','3');
    assert.equal(q('.azp-quantity-total strong').textContent,'3.000,00 kr.');
    assert.equal(q('.azp-sticky strong').textContent,'3.000,00 kr.');
    q('.azp-choice input').click();
    assert.ok(q('.azp-quantity-total').hidden);
    assert.equal(q('.azp-sticky strong').textContent,'3.225,50 kr.');
    q('.azp-choice input').click();
    assert.equal(q('.azp-quantity-total').hidden,false);
    input('[name=quantity]','1');
    assert.equal(q('.azp-quantity-total').hidden,true);
    input('.azp-models input','VW golf 2016');
    assert.match(q('.azp-models p').textContent,/1 af 3/);
    assert.equal(q('ul li').hidden,false);
    assert.equal(q('ul li:last-child').hidden,false);
    input('.azp-models input','Skoda 2024');
    assert.equal(q('ul li:nth-child(2)').hidden,false);
    input('.azp-models input','Golf 1998');
    assert.equal(q('.azp-models a').hidden,false);
    q('.azp-clear').click();
    assert.equal(all('li[hidden]').length,0);
    assert.equal(q('.Wsrspfapp-review-count').textContent,'(20 anmeldelser)');
    assert.equal(q('.WsNudge-rev-item-verify').textContent,'Verificeret');
    assert.equal(q('.wiser_review p').textContent,'Verifisert');
    const film=q('.azp-film');
    function activate() {
        const click = new w.MouseEvent('click',{bubbles:true,cancelable:true});
        // Suppress jsdom navigation after the real listener has run.
        let consumed;
        film.addEventListener('click',e=>{consumed=e.defaultPrevented;e.preventDefault();},{once:true});
        film.dispatchEvent(click);
        return consumed;
    }
    assert.equal(q('iframe'),null);
    w.wp_has_consent=()=>false;
    assert.equal(activate(),false);
    w.wp_has_consent=()=>true;
    d.cookie='cookieyes-consent=advertisement:no';
    assert.equal(activate(),false);
    assert.equal(q('iframe'),null);
    d.cookie='cookieyes-consent=advertisement:yes';
    assert.equal(activate(),true);
    assert.equal(q('iframe').src,'https://www.youtube-nocookie.com/embed/123456789ab?rel=0&hl=da');
    assert.equal(activate(),false);
    assert.equal(all('iframe').length,1);
    w.close();
}

{
    const {w,q,add,events,input}=page({language:'nb',variation:true,sheets:true});
    assert.ok(add.disabled && q('.azp-fast').disabled);
    q('.azp-choice input').click();
    assert.match(q('.azp-choose-option').textContent,/Velg variant/);
    q('[name=variation_id]').value='7';
    const item={display_price:1200,price_html:'1.200,00 kr.',is_purchasable:true,is_in_stock:true,variation_is_visible:true};
    events.get('found_variation.azp')(null,item);
    assert.equal(add.disabled,false);
    assert.equal(q('.azp-estimate strong').textContent,'1.425,50 kr.');
    assert.equal(q('.azp-breakdown li span').textContent,'1 × Radio · Sort');
    q('.azp-choice input').click();
    input('[name=quantity]','2');
    assert.equal(q('.azp-quantity-total strong').textContent,'2.400,00 kr.');
    q('.azp-choice input').click();
    events.get('found_variation.azp')(null,{...item,is_in_stock:false});
    assert.ok(add.disabled && q('.azp-fast').disabled && q('.azp-estimate').hidden);
    q('[name=variation_id]').value='0';
    events.get('reset_data.azp')();
    assert.equal(q('.azp-price').textContent,'1.000,00 kr.');
    assert.ok(add.disabled);
    w.close();
}

{
    const {w,d,q,all,input,submissions}=page({sheets:true});
    const fit=q('.azp-fit');
    let themeScrolls=0;
    d.addEventListener('click',e=>{if(e.target.matches('a[href^="#"]')) themeScrolls++;});
    fit.click();
    assert.ok(q('#fit').open);
    assert.equal(themeScrolls,0);
    assert.equal(fit.getAttribute('aria-controls'),'fit');
    input('.azp-models input','Ford Transit 2018');
    assert.match(q('.azp-models p').textContent,/1 af 5/);
    input('.azp-models input','Ford Transit 2002');
    assert.match(q('.azp-models p').textContent,/0 af 5/);
    input('.azp-models input','Caddy 2015');
    assert.equal(q('.azp-cable').hidden,true);
    input('.azp-models input','Caddy 2018');
    assert.equal(q('.azp-cable').hidden,false);
    q('#fit .azp-sheet-close').click();
    assert.ok(q('#azp-part-cars + .azp-models + ul'));
    q('.azp-second-fit').click();
    assert.equal(q('.azp-fit-rows input').value,'Caddy 2018');
    q('.azp-cable').click();
    assert.equal(q('#fit').open,false);
    assert.equal(all('.azp-models').length,1);
    assert.equal(q('#q99 img').hasAttribute('src'),false);
    q('#azp-extra-99 a').click();
    assert.ok(q('#q99').open);
    assert.equal(q('#q99 img').src,'https://store.invalid/extra.jpg');
    assert.equal(all('.azp-choice input:checked').length,0);
    q('#q99 .azp-toggle-extra').click();
    assert.ok(!q('#q99').open);
    assert.equal(q('.azp-sticky a').hash,'#azp-combination');
    assert.equal(q('.azp-breakdown li').textContent,'1 × Radio1.000,00 kr.');
    q('#azp-extra-101 input').click();
    assert.equal(all('.azp-breakdown li').length,3);
    q('.azp-breakdown button').click();
    assert.equal(q('.azp-estimate strong').textContent,'1.329,00 kr.');
    assert.equal(d.activeElement.getAttribute('aria-label'),'Fjern Extra 101');
    q('#azp-extra-101 a').click();
    assert.equal(q('#q101 .azp-toggle-extra span').textContent,'Fjern');
    q('#q101 .azp-toggle-extra').click();
    assert.equal(q('.azp-sticky a').hash,'#azp-buy');
    assert.equal(q('.azp-together').hidden,true);
    assert.equal(submissions.length,0);
    w.close();
}

{
    const {w,q,input}=page({sheets:true,manual:true});
    input('.azp-models input','Peugeot 307 2006');
    assert.equal(q('#manual').hidden,false);
    assert.equal(q('.azp-models p').textContent,'Kontrollér årgang');
    assert.equal(q('.azp-models a').hidden,true);
    input('.azp-models input','Peugeot 207 2006');
    assert.equal(q('#manual').hidden,true);
    assert.equal(q('.azp-models a').hidden,false);
    input('.azp-models input','2017');
    assert.equal(q('#manual').hidden,true);
    input('.azp-models input','årgang');
    assert.equal(q('#manual').hidden,true);
    w.close();
}
{
    const {w,q,all,submissions}=page({sheets:true,saved:{}});
    w.dispatchEvent(new w.Event('load'));
    assert.equal(all('.azp-saved').length,1);
    assert.equal(q('.azp-saved').textContent,'Find min bil');
    assert.equal(q('.azp-models input').value,'');
    q('.azp-saved').click();
    assert.ok(q('#fit').open);
    assert.equal(q('.azp-fit-rows input').value,'Volkswagen Caddy 2018');
    assert.equal(q('.azp-cable').hidden,false);
    assert.equal(all('.azp-choice input:checked').length,0);
    q('#fit .azp-sheet-close').click();
    q('#azf-clear-saved').click();
    assert.equal(q('.azp-models input').value,'');
    assert.equal(q('.azp-saved'),null);
    assert.equal(submissions.length,0);
    w.close();
}
for(const saved of [{off:true},{stop:true},{universal:true},{check:true},{mismatch:true},
    {label:'Volkswagen Caddy (2002)'},{label:'Volkswagen Caddy Max (2018)'},{label:'Mazda 3 (2018)'}]) {
    const {w,q}=page({sheets:true,saved});
    assert.equal(q('.azp-saved'),null);
    w.close();
}
{
    const {w,q}=page({preview:true});
    assert.equal(q('.is-ready'),null);
    assert.equal(q('.azp-qty'),null);
    w.close();
}
{
    const {w,q,input,move,submissions}=page({mobile:true});
    const dock=q('.azp-sticky'), buy=q('.azp-dock-buy'), link=q('[data-selection]');
    move(950);
    assert.ok(!dock.hidden && buy.hidden && !link.hidden);
    assert.equal(link.textContent,'Gå til køb');
    move(600);
    assert.ok(dock.hidden);
    move(-100);
    assert.ok(!dock.hidden && !buy.hidden && link.hidden);
    assert.equal(buy.textContent,'Læg i kurv');
    assert.equal(q('.azp-dock-title').textContent,'Demo radio');
    q('article').getBoundingClientRect=()=>({height:3000,bottom:390});
    move(-2000);
    assert.ok(dock.hidden);
    // Hide before the next section's buttons can cover the sticky action.
    q('article').getBoundingClientRect=()=>({height:1800,bottom:810});
    move(-980);
    assert.ok(dock.hidden);
    q('article').getBoundingClientRect=()=>({height:1800,bottom:865});
    move(-925);
    assert.ok(!dock.hidden);
    q('article').getBoundingClientRect=()=>({height:3000,bottom:2600});
    move(-100);
    assert.ok(!dock.hidden);
    input('[name=quantity]','2');
    assert.equal(q('.azp-dock-total small').textContent,'2 stk.');
    assert.equal(q('.azp-sticky strong').textContent,'2.000,00 kr.');
    q('.azp-choice input').click();
    assert.equal(buy.textContent,'Læg valgte i kurv');
    assert.equal(q('.azp-dock-review').textContent,'Dit valg (1)');
    assert.equal(q('.azp-dock-review').hash,'#azp-combination');
    assert.equal(q('.azp-sticky strong').textContent,'2.225,50 kr.');
    buy.click();
    assert.equal(submissions.length,1);
    assert.equal(submissions[0].get('add-to-cart'),'1');
    assert.equal(submissions[0].get('quantity'),'2');
    assert.deepEqual(submissions[0].getAll('azp_extras[]'),['99']);
    assert.ok(!submissions[0].has('azp_fast'));
    q('.azp-order').getBoundingClientRect=()=>({top:500,bottom:550});
    move(-120);
    assert.ok(dock.hidden);
    q('.azp-order').getBoundingClientRect=()=>({top:900,bottom:950});
    input('[name=quantity]','5');
    assert.ok(buy.hidden && !link.hidden && !dock.hidden);
    assert.equal(link.textContent,'Tjek antal');
    buy.click();
    assert.equal(submissions.length,1);
    q('[name=quantity]').focus();
    assert.ok(dock.hidden);
    q('[name=quantity]').blur();
    input('[name=quantity]','1');
    assert.ok(!dock.hidden && !buy.hidden);
    q('#q99').showModal();
    move(-120);
    assert.ok(dock.hidden);
    q('#q99').close();
    w.innerWidth=1024;
    move(-120);
    assert.ok(!dock.hidden && buy.hidden && !link.hidden);
    assert.equal(link.hash,'#azp-combination');
    w.close();
}
{
    const {w,q,add,move,d,events,submissions}=page({mobile:true,variation:true});
    const buy=q('.azp-dock-buy'), link=q('[data-selection]');
    assert.equal(q('.values').getAttribute('role'),'radiogroup');
    assert.equal(d.getElementById(q('.values').getAttribute('aria-labelledby')).textContent,'Farve');
    q('.variations-2').getBoundingClientRect=()=>({top:805,bottom:865,height:60});
    move(880);
    assert.ok(q('.azp-sticky').hidden);
    q('.variations-2').getBoundingClientRect=()=>({top:900,bottom:960,height:60});
    move(980);
    assert.ok(!q('.azp-sticky').hidden);
    assert.ok(buy.hidden && add.disabled);
    assert.equal(link.textContent,'Vælg farve');
    link.click();
    assert.equal(d.activeElement,q('input[type=radio]'));
    move(-100);
    buy.click();
    assert.equal(submissions.length,0);
    q('.azp-choice input').click();
    q('[name=variation_id]').value='7';
    const item={display_price:1200,price_html:'1.200,00 kr.',is_purchasable:true,is_in_stock:true,variation_is_visible:true};
    events.get('found_variation.azp')(null,item);
    assert.ok(!buy.hidden && !add.disabled);
    buy.click();
    assert.equal(submissions[0].get('variation_id'),'7');
    assert.equal(submissions[0].get('azp_extras[]'),'99');
    events.get('found_variation.azp')(null,{...item,is_in_stock:false});
    assert.ok(buy.hidden && add.disabled);
    buy.click();
    assert.equal(submissions.length,1);
    w.close();
}
{
    const {w,q,move}=page({mobile:true,direct:false});
    q('.azp-choice input').click();
    assert.equal(q('[data-selection]').hash,'#azp-combination');
    q('.azp-sticky').dataset.early='0';
    move(880);
    assert.ok(q('.azp-sticky').hidden);
    w.close();
}
{
    const {w,d,q,all,submissions,move}=page({mobile:true,productField:'colour'});
    const field=q('select.wapf-input'), buttons=all('.azp-field-options button');
    assert.ok(field.classList.contains('azp-field-source'));
    assert.equal(field.value,'');
    assert.equal(q('[data-selection]').textContent,'Vælg farve');
    assert.equal(all('.azp-field-options [aria-checked=true]').length,0);
    q('.azp-choice input').click();
    assert.ok(q('.azp-order').hidden && q('.azp-fast').disabled && q('.azp-dock-buy').hidden);
    assert.equal(q('.azp-choose-option').textContent,'Vælg farve ↑');
    q('[data-selection]').click();
    assert.equal(d.activeElement,buttons[0]);
    assert.ok(!q('.azp-field-hint').hidden);
    assert.equal(submissions.length,0);
    buttons[0].dispatchEvent(new w.KeyboardEvent('keydown',{key:'ArrowRight'}));
    assert.equal(d.activeElement,buttons[1]);
    assert.equal(buttons[1].getAttribute('aria-checked'),'true');
    assert.equal(q('.azp-breakdown li span').textContent,'1 × Radio · Grå/hvid');
    assert.equal(field.value,'b');
    assert.ok(!q('.azp-order').hidden && !q('.azp-fast').disabled && q('.azp-field-hint').hidden);
    move(-150);
    q('.azp-dock-buy').click();
    assert.equal(submissions.length,1);
    assert.deepEqual(submissions[0].getAll('wapf[field_abc]'),['b']);
    assert.deepEqual(submissions[0].getAll('azp_extras[]'),['99']);
    field.value='';
    field.dispatchEvent(new w.Event('change',{bubbles:true}));
    assert.ok(q('.azp-dock-buy').hidden && q('.azp-order').hidden);
    assert.equal(all('.azp-field-options [aria-checked=true]').length,0);
    w.close();
}
{
    const {w,d,q}=page({mobile:true,productField:'model'});
    assert.equal(q('[data-selection]').textContent,'Vælg model');
    assert.ok(!q('.wapf-input').classList.contains('azp-field-source'));
    q('[data-selection]').click();
    assert.equal(d.activeElement,q('.wapf-input'));
    w.close();
}
{
    const {w,q,input}=page({mobile:true,quantityTotal:false});
    const minus=q('.azp-qty button:first-child'), plus=q('.azp-qty button:last-child');
    assert.equal(minus.getAttribute('aria-disabled'),'true');
    plus.click();
    assert.equal(minus.getAttribute('aria-disabled'),'false');
    assert.equal(q('.azp-sticky strong').textContent,'2.000,00 kr.');
    input('[name=quantity]','4');
    assert.equal(plus.getAttribute('aria-disabled'),'true');
    plus.click();
    assert.equal(q('[name=quantity]').value,'4');
    assert.equal(q('.azp-sticky strong').textContent,'4.000,00 kr.');
    w.close();
}
{
    const {w,q,add}=page({mobile:true,autoCancel:false});
    const form=q('#f');
    const submit=()=>form.dispatchEvent(new w.SubmitEvent('submit',{submitter:add,cancelable:true}));
    assert.equal(submit(),true);
    assert.equal(submit(),false);
    assert.equal(form.getAttribute('aria-busy'),'true');
    assert.equal(q('.azp-feedback').textContent,'Lægger i kurven…');
    assert.equal(new w.FormData(form,add).get('add-to-cart'),'1');
    w.dispatchEvent(new w.Event('pageshow'));
    assert.ok(!form.hasAttribute('aria-busy'));
    assert.equal(q('.azp-feedback').textContent,'');
    assert.equal(submit(),true);
    w.close();
}
{
    const {w,q}=page({mobile:true});
    const toggle=q('.azp-gallery-toggle'), image=q('.azp-main-img'), dialog=q('.azp-dialog');
    toggle.click();
    assert.equal(toggle.getAttribute('aria-expanded'),'true');
    q('.azp-thumbs a').click();
    assert.match(image.srcset,/800w/);
    image.click();
    assert.ok(dialog.open);
    q('.azp-gallery').dispatchEvent(new w.KeyboardEvent('keydown',{key:'ArrowRight'}));
    assert.equal(q('.azp-dialog img').src,'https://store.invalid/back');
    assert.equal(image.hasAttribute('srcset'),false);
    assert.equal(q('.azp-gallery-toggle span').textContent,'2 / 2');
    q('.azp-dismiss').click();
    const touch=(type,x,y)=>q('.azp-photo').dispatchEvent(Object.assign(new w.Event(type),{
        touches:type==='touchstart'?[{clientX:x,clientY:y}]:[],changedTouches:[{clientX:x,clientY:y}]
    }));
    touch('touchstart',280,250);touch('touchend',220,60);
    assert.equal(q('.azp-count').textContent,'2 / 2');
    touch('touchstart',280,250);touch('touchend',110,255);
    assert.equal(q('.azp-count').textContent,'1 / 2');
    image.click();
    assert.ok(!dialog.open);
    w.close();
}
{
    const {w,q,all}=page({mobile:true,mobileImage:true});
    const image=q('.azp-main-img'), source=q('.azp-responsive source');
    assert.equal(source.media,'(max-width: 900px)');
    all('.azp-thumbs a')[1].click();
    assert.equal(source.media,'not all');
    assert.equal(image.alt,'Bag');
    all('.azp-thumbs a')[0].click();
    assert.equal(source.media,'(max-width: 900px)');
    assert.match(image.srcset,/800w/);
    Object.defineProperty(image,'currentSrc',{value:'https://store.invalid/uploads/azom-produktsida/first.webp'});
    image.dispatchEvent(new w.Event('error'));
    assert.equal(q('.azp-responsive source'),null);
    assert.match(image.srcset,/800w/);
    all('.azp-thumbs a')[1].click();
    all('.azp-thumbs a')[0].click();
    assert.equal(q('.azp-responsive source'),null);
    w.close();
}
async function shipping() {
    const dom=new JSDOM('',{url:'https://store.invalid/product/'});
    const body=fs.readFileSync(path.resolve(__dirname,'../../wordpress-plugin/azom-produktsida/assets/terms.js'));
    const {answers}=await import('data:text/javascript;base64,'+body.toString('base64'));
    const original=global.fetch;
    global.document=dom.window.document;
    global.location=dom.window.location;
    const url='/terms-of-use/';
    let response, calls=0;
    global.fetch=async (target,options)=>{
        calls++;
        assert.equal(target,'https://store.invalid/terms-of-use/');
        assert.equal(options.credentials,'omit');
        assert.equal(options.referrerPolicy,'no-referrer');
        assert.equal(options.redirect,'error');
        return {ok:true,headers:new Headers({'content-type':'text/html'}),text:async()=>response};
    };
    try {
        for(const target of ['https://other.invalid'+url,'/the-cart/',url+'?debug',url+'#test']){
            await assert.rejects(answers(target,'da'),/Unsupported/);
        }
        assert.equal(calls,0);
        const fixture=heading=>'<h2 class="terms-head">'+heading+'</h2><section class="faq01_container">'+
            '<div class="faq01_click_wrap"><h3>Spørgsmål?</h3><div class="faq01-comment">'+
            '<p>Svaret.<br>Flere detaljer.<script>forbidden()</script><img src="x"><a href="/abc">Hjælpecenter</a></p>'+
            '<p>Undtagelse.</p></div></div></section>';
        response='<div class="terms-container">'+fixture('1. Fragt')+fixture('2. Retur')+fixture('3. Andet')+'</div>';
        const result=await answers(url,'da');
        assert.equal(result.querySelectorAll('details').length,2);
        assert.equal(result.querySelectorAll('details[open]').length,1);
        assert.equal(result.querySelectorAll('p').length,4);
        assert.match(result.textContent,/Undtagelse/);
        assert.doesNotMatch(result.textContent,/Andet|forbidden|Hjælpecenter/);
        assert.equal(result.querySelector('img,a,iframe,script'),null);
        await assert.rejects(answers(url,'nb'),/Missing/);
        response=response.replace('1. Fragt','1. Frakt');
        assert.equal((await answers(url,'nb')).querySelector('h4').textContent,'Frakt');
        response='<div class="terms-container">'+fixture('1. Fragt')+'</div>';
        await assert.rejects(answers(url,'da'),/Missing/);
    } finally {
        dom.window.close();
        delete global.location;
        delete global.document;
        global.fetch=original;
    }
}
{
    const {w,q,all,d,submissions}=page({mobile:true,review:true});
    const sheet=q('#azp-selection'), first=q('#azp-extra-99 input'), second=q('#azp-extra-101 input');
    const open=q('.azp-dock-review');
    assert.equal(open.getAttribute('aria-controls'),sheet.id);
    q('#azp-extra-99 a').click();
    assert.equal(q('#q99 .azp-prospect').hidden,false);
    assert.equal(q('#q99 .azp-prospect strong').textContent,'1.225,50 kr.');
    assert.equal(first.checked,false);
    q('#q99 .azp-toggle-extra').click();
    assert.equal(first.checked,true);
    assert.equal(q('.single_add_to_cart_button').textContent,'Læg valgte i kurv');
    assert.equal(q('.azp-count-chosen').textContent,'Dit valg (1) · 1.225,50 kr.');
    assert.equal(q('.azp-camera-hint').hidden,true);
    q('.azp-qty button:last-child').click();
    q('#azp-extra-101 a').click();
    assert.equal(q('#q101 .azp-prospect strong').textContent,'2.554,50 kr.');
    q('#q101 .azp-toggle-extra').click();
    assert.equal(q('#azp-extra-101 + .azp-camera-hint').hidden,false);
    q('#azp-extra-99 a').click();
    assert.equal(q('#q99 .azp-prospect span').textContent,'Uden');
    assert.equal(q('#q99 .azp-prospect strong').textContent,'2.329,00 kr.');
    q('#q99 .azp-sheet-close').click();
    open.click();
    assert.ok(sheet.open);
    assert.equal(w.location.hash,'');
    assert.equal(q('.azp-review-main span').textContent,'2 × Radio');
    assert.equal(q('.azp-selection .azp-camera-note').hidden,false);
    assert.equal(q('.azp-review-price strong').textContent,'2.554,50 kr.');
    assert.equal(q('.azp-stepper span').textContent,'2');
    for(let i=0;i<5;i++) q('.azp-stepper button:last-child').click();
    assert.equal(q('.azp-stepper span').textContent,'4');
    assert.equal(q('.azp-stepper button:last-child').getAttribute('aria-disabled'),'true');
    assert.equal(q('.azp-review-price strong').textContent,'4.554,50 kr.');
    assert.equal(q('.azp-estimate strong').textContent,'4.554,50 kr.');
    q('.azp-stepper button').click();
    q('.azp-lines button').click();
    assert.equal(q('.azp-review-price strong').textContent,'3.329,00 kr.');
    assert.equal(q('.azp-selection .azp-camera-note').hidden,true);
    assert.equal(first.checked,false);
    assert.equal(d.activeElement,q('.azp-lines button'));
    q('.azp-restore button').click();
    assert.equal(first.checked,true);
    assert.equal(q('.azp-review-price strong').textContent,'3.554,50 kr.');
    assert.equal(q('#azp-extra-99 + .azp-camera-hint').hidden,false);
    assert.equal(q('.azp-restore').hidden,true);
    q('.azp-lines button').click();
    q('.azp-lines button').click();
    assert.equal(second.checked,false);
    assert.equal(q('.single_add_to_cart_button').textContent,'Læg i kurv');
    assert.equal(d.activeElement,q('.azp-restore button'));
    assert.equal(q('.azp-review-price strong').textContent,'3.000,00 kr.');
    assert.equal(q('.azp-review-action').textContent,'Læg i kurv');
    assert.equal(all('.azp-lines li').length,0);
    assert.equal(submissions.length,0);
    q('.azp-restore button').click();
    q('.azp-review-action').click();
    assert.equal(sheet.open,false);
    assert.equal(submissions.length,1);
    assert.equal(submissions[0].get('quantity'),'3');
    assert.deepEqual(submissions[0].getAll('azp_extras[]'),['101']);
    assert.equal(submissions[0].get('azp_fast'),null);
    w.close();
}

{
    const {w,d,q,submissions,input}=page({mobile:true,review:true,productField:'colour'});
    q('.azp-choice input').click();
    q('.azp-count-chosen').click();
    assert.equal(q('.azp-review-action').textContent,'Vælg farve');
    q('.azp-review-action').click();
    assert.equal(submissions.length,0);
    assert.equal(d.activeElement,q('.azp-field-options button'));
    q('.azp-field-options button:last-child').click();
    q('.azp-dock-review').click();
    assert.equal(q('.azp-review-main span').textContent,'1 × Radio · Grå/hvid');
    q('.azp-edit').click();
    assert.equal(d.activeElement,q('.azp-field-options button:last-child'));
    assert.equal(submissions.length,0);
    input('[name=quantity]','0');
    q('.azp-count-chosen').click();
    assert.equal(q('.azp-review-price').hidden,true);
    assert.equal(q('.azp-review-action').textContent,'Tjek antal');
    q('.azp-review-action').click();
    assert.equal(d.activeElement,q('[name=quantity]'));
    assert.equal(submissions.length,0);
    q('.azp-extra-info').click();
    assert.ok(q('.azp-prospect').hidden);
    w.close();
}

{
    const {w,d,q,events,submissions}=page({mobile:true,review:true,direct:false,variation:true});
    q('.azp-extra-info').click();
    assert.ok(q('.azp-prospect').hidden);
    q('.azp-toggle-extra').click();
    q('[name=variation_id]').value='7';
    const item={display_price:1200,price_html:'1.200,00 kr.',is_purchasable:true,is_in_stock:true,variation_is_visible:true};
    events.get('found_variation.azp')(null,item);
    const trigger=q('a[data-selection]');
    assert.equal(trigger.hash,'#azp-combination');
    trigger.click();
    assert.ok(q('#azp-selection').open);
    assert.equal(q('.azp-review-price strong').textContent,'1.425,50 kr.');
    q('#azp-selection .azp-sheet-close').click();
    assert.equal(d.activeElement,trigger);
    trigger.click();
    events.get('found_variation.azp')(null,{...item,is_in_stock:false});
    assert.ok(q('.azp-review-price').hidden);
    q('.azp-review-action').click();
    assert.equal(submissions.length,0);
    w.close();
}
{
    const {w,q,add,submissions}=page({mobile:true,review:true,dialogSupport:false,bundleLabel:false});
    q('.azp-choice input').click();
    assert.equal(q('.azp-count-chosen').hash,'#azp-combination');
    assert.equal(q('.azp-dock-review').hasAttribute('aria-haspopup'),false);
    assert.equal(add.textContent,'Læg i kurv');
    assert.ok(!q('.azp-together').hidden);
    q('.azp-order').click();
    assert.equal(submissions.length,1);
    assert.deepEqual(submissions[0].getAll('azp_extras[]'),['99']);
    w.close();
}

{
    const {w,q,submissions}=page({mobile:true,review:true});
    q('.azp-choice input').click();
    q('.azp-dock-review').click();
    q('.azp-lines button').click();
    assert.equal(q('.azp-review-action').textContent,'Læg i kurv');
    q('.azp-review-action').click();
    assert.equal(submissions.length,1);
    assert.equal(submissions[0].get('quantity'),'1');
    assert.deepEqual(submissions[0].getAll('azp_extras[]'),[]);
    assert.equal(submissions[0].get('azp_fast'),null);
    w.close();
}

{
    const {w,q,all,submissions}=page({mobile:true,review:true,filters:true});
    assert.equal(all('.azp-item[hidden]').length,0);
    q('#azp-extra-99 input').click();
    q('[data-filter=media]').click();
    assert.equal(q('[aria-pressed=true]').dataset.filter,'media');
    assert.ok(q('#azp-extra-99').hidden && q('#azp-extra-99 input').checked);
    assert.match(q('.azp-filter-info span').textContent,/1 af 3 · 1 valgt/);
    q('#azp-extra-101 input').click();
    q('[data-filter=camera]').click();
    assert.match(q('.azp-filter-info span').textContent,/2 valgt/);
    assert.equal(q('.azp-estimate strong').textContent,'1.554,50 kr.');
    q('.azp-dock-review').click();
    q('.azp-lines button').click();
    assert.match(q('.azp-filter-info span').textContent,/1 valgt/);
    q('.azp-restore button').click();
    q('#azp-selection').close();
    q('.azp-fit').click();
    q('.azp-cable').click();
    assert.equal(all('.azp-item[hidden]').length,0,'a cable link must reveal its target');
    q('[data-filter=equipment]').click();
    q('.azp-filter-info button').click();
    assert.equal(w.document.activeElement,q('[data-filter=all]'));
    q('[data-filter=media]').click();
    q('.azp-dock-buy').click();
    assert.deepEqual(submissions[0].getAll('azp_extras[]'),['99','101']);
    w.close();
}
{
    const {w,d,q,all,submissions}=page({mobile:true,review:true,filters:true});
    const [badge,text]=all('.azp-inline');
    let displacement=0;
    w.scrollBy=({top})=>{displacement+=top;};
    for (const trigger of [badge,text]) trigger.getBoundingClientRect=()=>{
        const top=350+(q('.azp-together').hidden?0:340)-displacement;
        return {height:28,top,bottom:top+28};
    };
    q('[data-filter=camera]').click();
    badge.click();
    assert.ok(q('#q101').open && !q('#q101').closest('[hidden]'));
    assert.equal(q('#q101 .azp-prospect strong').textContent,'1.329,00 kr.');
    q('#q101 .azp-toggle-extra').click();
    assert.equal(d.activeElement,badge);
    assert.equal(displacement,340,'keep the same line in view when the receipt grows above it');
    assert.ok(q('#azp-extra-101').hidden && q('#azp-extra-101 input').checked);
    assert.equal(q('[data-filter=camera]').getAttribute('aria-pressed'),'true');
    assert.equal(all('.azp-inline.is-chosen').length,2);
    text.click();
    assert.equal(q('#q101 .azp-prospect strong').textContent,'1.000,00 kr.');
    q('#q101 .azp-toggle-extra').click();
    assert.equal(d.activeElement,text);
    assert.equal(displacement,0,'removal preserves the reading position too');
    assert.equal(text.getAttribute('aria-label'),'DAB+ · 329 kr.');
    assert.equal(all('.azp-inline.is-chosen').length,0);
    assert.equal(submissions.length,0);
    w.close();
}
{
    const {w,q,all}=page({mobile:true,viewer:true});
    const open=q('.azp-dialog'), canvas=q('.azp-canvas'), image=q('.azp-canvas img');
    const key=(target,key,extra={})=>target.dispatchEvent(new w.KeyboardEvent('keydown',{key,bubbles:true,cancelable:true,...extra}));
    assert.equal(all('.azp-filmstrip img').length,0);
    q('.azp-zoom').click();
    assert.equal(all('.azp-filmstrip img').length,2);
    assert.equal(q('.azp-view-head span').textContent,'1 / 2');
    assert.equal(image.style.width,'360px');
    image.dispatchEvent(new w.MouseEvent('click',{clientX:280,clientY:100,bubbles:true}));
    assert.equal(image.style.width,'720px');
    assert.equal(canvas.scrollLeft,360);
    assert.equal(q('#azp-view-help').textContent,'Move');
    key(canvas,'ArrowRight');
    assert.equal(image.src,'https://store.invalid/big');
    assert.equal(canvas.scrollLeft,424);
    key(open,'+');
    key(open,'+');
    assert.equal(image.style.width,'1080px');
    key(open,'-',{ctrlKey:true});
    assert.equal(image.style.width,'1080px','native browser zoom stays available');
    q('.azp-filmstrip button:last-child').click();
    assert.equal(image.style.width,'360px');
    assert.equal(q('.azp-view-head span').textContent,'2 / 2');
    assert.equal(q('[data-scale="1"]').getAttribute('aria-pressed'),'true');
    assert.equal(q('.azp-filmstrip [aria-current=true]').tabIndex,0);
    key(canvas,'ArrowLeft');
    assert.equal(image.src,'https://store.invalid/big');
    q('[data-scale="3"]').click();
    q('.azp-dismiss').click();
    q('.azp-zoom').click();
    assert.equal(image.style.width,'360px');
    assert.equal(all('.azp-filmstrip img').length,2);
    w.close();
}
for (const standalone of [true,false]) {
    const {w,q,all,submissions}=page({mobile:true,review:true,productField:'colour',picker:true,standalone});
    const sheet=q('#azp-selection'), go=q('.azp-review-action');
    if (!standalone) q('#azp-extra-101 input').click();
    const link=q('.azp-sticky a[data-selection]');
    assert.equal(link.getAttribute('aria-controls'),sheet.id);
    link.click();
    assert.ok(sheet.open && !q('.azp-picker').hidden && go.disabled);
    assert.equal(all('.azp-picker button[aria-pressed=true]').length,0);
    go.click();
    assert.equal(submissions.length,0);
    q('.azp-picker button[data-value=b]').click();
    assert.equal(submissions.length,0);
    assert.equal(q('.wapf-input').value,'b');
    assert.equal(q('.azp-field-options [aria-checked=true]').textContent,'Grå/hvid');
    assert.ok(!go.disabled);
    sheet.close();
    assert.ok(!q('.azp-dock-review').hidden);
    if (standalone) assert.equal(q('.azp-dock-review').textContent,'Grå/hvid');
    q('.azp-dock-review').click();
    assert.ok(sheet.open);
    q('.azp-picker button[data-value=a]').click();
    q('.azp-stepper button:last-child').click();
    assert.equal(q('.azp-review-price strong').textContent,standalone?'2.000,00 kr.':'2.329,00 kr.');
    go.click();
    assert.equal(submissions.length,1);
    assert.deepEqual(submissions[0].getAll('wapf[field_abc]'),['a']);
    assert.deepEqual(submissions[0].getAll('azp_extras[]'),standalone?[]:['101']);
    assert.equal(submissions[0].get('quantity'),'2');
    assert.equal(submissions[0].get('azp_fast'),null);
    w.close();
}
{
    const {w,q,events,submissions}=page({mobile:true,review:true,variation:true,picker:true});
    const sheet=q('#azp-selection'), go=q('.azp-review-action');
    const choose=q('.azp-choose-option');
    q('#azp-extra-99 input').click();
    choose.click();
    assert.ok(sheet.open && go.disabled);
    q('.azp-picker button[data-value="Grå/hvid"]').click();
    assert.equal(q('.values input:checked').value,'Grå/hvid');
    assert.equal(submissions.length,0);
    q('[name=variation_id]').value='3386';
    const found=events.get('found_variation.azp');
    const data={variation_id:3386,is_in_stock:true,variation_is_visible:true,is_purchasable:true,display_price:1500,attributes:{attribute_colour:'Sort'}};
    found({},data);
    assert.ok(go.disabled,'an out of date response cannot enable the new option');
    found({},{...data,attributes:{attribute_colour:'Grå/hvid'},is_in_stock:false});
    assert.ok(go.disabled);
    found({},{...data,attributes:{attribute_colour:'Grå/hvid'}});
    assert.ok(!go.disabled);
    assert.equal(q('.azp-review-price strong').textContent,'1.725,50 kr.');
    go.click();
    assert.equal(submissions.length,1);
    assert.equal(submissions[0].get('variation_id'),'3386');
    w.close();
}
{
    const {w,q,d}=page({mobile:true,review:true,productField:'colour',picker:true});
    q('.wapf-input option:last-child').disabled=true;
    q('.azp-sticky a[data-selection]').click();
    assert.ok(!q('#azp-selection').open);
    assert.equal(d.activeElement,q('.azp-field-options button'));
    w.close();
}
async function variationStartup(){
    const {w,q,add}=page({mobile:true,variation:true,initializing:true});
    try {
        const radio=q('[name=attribute_colour][type=radio]');
        assert.ok(radio.disabled && add.disabled);
        assert.equal(q('.values').getAttribute('aria-busy'),'true');
        assert.equal(q('.azp-option-hint').textContent,'Henter valgmuligheder…');
        radio.disabled=false;
        await Promise.resolve();
        assert.equal(q('.values').getAttribute('aria-busy'),'false');
        assert.equal(q('.azp-option-hint').textContent,'Vælg en variant for at fortsætte.');
        assert.ok(!radio.checked && add.disabled);
    } finally { w.close(); }
}
variationStartup().then(shipping).then(()=>console.log('Product interactions passed')).catch(error=>{console.error(error);process.exitCode=1;});
