(() => {
  'use strict';
  const form=document.getElementById('azck-form');
  if (!form) return;
  const $=selector=>form.querySelector(selector);
  const all=selector=>[...form.querySelectorAll(selector)];
  const field=key=>form.elements.namedItem('azck['+key+']');
  const controls=Array.from(form.elements).filter(el=>el.name.startsWith('azck['));
  const get=el=>el.type==='checkbox'?el.checked:el.value;
  const set=(el,value)=>{ if (el.type==='checkbox') el.checked=value; else el.value=value; };
  const snapshot=()=>new Map(controls.map(el=>[el,get(el)]));
  const initial=snapshot();
  const changes=()=>controls.filter(el=>get(el)!==initial.get(el));
  const links=all('nav a'), demo=$('#ck-demo'), editor=$('#ck-language'), filter=$('#ck-filter');
  const mode=$('#ck-mode'), revert=$('#ck-revert'), state=$('#ck-state');
  const defaultMode=mode.value, previewJump=$('#ck-preview-jump');
  const custom=$('#ck-custom'), clearFilter=$('#ck-clear-filter');
  const count=$('#ck-dirty'), toast=$('#ck-state-save'), error=$('#ck-save-error');
  const dialog=document.getElementById('ck-review');
  const resetConfirm=form.elements.azck_confirm;
  const url=new URL(location.href), saved=document.getElementById('ck-saved');
  const jump=document.createElement('select');
  jump.id='ck-jump';
  jump.setAttribute('aria-label','Välj avsnitt');
  for (const link of links) jump.add(new Option(link.textContent,link.hash));
  $('nav').after(jump);
  let dirty=false, panel='oversikt', undo=null, busy=false, nativeSubmit=null;
  const requested=url.searchParams.get('editor');
  editor.value=location.hash==='#azck-texter' && ['da','nb'].includes(requested)?requested:field('language').value;
  if (saved) {
    url.searchParams.delete('saved');
    history.replaceState(history.state,'',url);
  }
  previewJump.hidden=false;
  $('#ck-find').hidden=false;
  $('#ck-filter-tools').hidden=false;
  $('#ck-live').hidden=false;
  form.classList.add('ck-ready');
  if (window.ResizeObserver) {
    const toolbar=$('.ck-bar');
    new ResizeObserver(()=>{
      form.style.setProperty('--ck-toolbar',toolbar.offsetHeight+'px');
    }).observe(toolbar);
  }

  function light(hex) {
    return [.2126,.7152,.0722].reduce((sum,w,i)=>{
      const v=parseInt(hex.slice(1+i*2,3+i*2),16)/255;
      return sum+w*(v<=.04045?v/12.92:((v+.055)/1.055)**2.4);
    },0);
  }
  function checkContrast() {
    const ratio=(a,b)=>(Math.max(a,b)+.05)/(Math.min(a,b)+.05);
    const c=key=>light(field('kco][color_'+key).value);
    const pairs=[
      ['button_text','button',4.5,'knapptext och knapp'],
      ['header','background',4.5,'rubrik och bakgrund'],
      ['link','background',4.5,'länkar och bakgrund'],
      ['checkbox_checkmark','checkbox',3,'bock och kryssruta']
    ];
    const low=pairs.find(([a,b,min])=>ratio(c(a),c(b))<min);
    const warning=$('#ck-contrast-kco');
    warning.hidden=!low;
    warning.textContent=low?'Öka kontrasten mellan '+low[3]+'.':'';
    const kp=$('#ck-contrast-kp');
    kp.hidden=ratio(light(field('kp][color_text').value),1)>=4.5;
    kp.textContent=kp.hidden?'':'Välj mörkare text för en vit bakgrund.';
    if (low && field('kco_style').checked) return ['kustom',field('kco][color_'+low[0]),warning];
    if (!kp.hidden && field('kp_style').checked) return ['klarna',field('kp][color_text'),kp];
  }
  function search() {
    const q=filter.value.trim().toLocaleLowerCase('sv');
    let hits=0, own=0;
    for (const group of all('[data-lang]')) {
      group.hidden=group.dataset.lang!==editor.value;
      for (const row of group.querySelectorAll('.ck-copy')) {
        const input=row.querySelector('input,textarea');
        const edited=input.value.trim()!=='';
        const matches=!q || [row.querySelector('label').textContent,input.placeholder,input.value]
          .join(' ').toLocaleLowerCase('sv').includes(q);
        row.querySelector('[data-standard]').hidden=!edited;
        row.hidden=(!matches || (custom.checked && !edited)) && document.activeElement!==input;
        if (!group.hidden && edited) own++;
        if (!group.hidden && !row.hidden) hits++;
      }
    }
    clearFilter.hidden=!q && !custom.checked;
    $('#ck-hits').textContent=q||custom.checked
      ?(hits?hits+(hits===1?' träff':' träffar'):'Inga träffar. Rensa filtren eller byt språk.')
      :(own?own+(own===1?' egen text':' egna texter'):'Alla texter använder standardvärden.');
  }
  function resetSearch() {
    filter.value='';
    custom.checked=false;
    search();
  }
  clearFilter.addEventListener('click',()=>{ resetSearch();filter.focus(); });
  for (const button of all('[data-standard]')) button.addEventListener('click',()=>{
    const input=button.closest('.ck-copy').querySelector('input,textarea');
    input.value='';
    if (custom.checked || filter.value.trim()) filter.focus({preventScroll:true});
    else input.focus();
    input.dispatchEvent(new Event('input',{bubbles:true}));
    if (input.closest('.ck-copy').hidden) filter.scrollIntoView({block:'center'});
    else input.focus();
  });
  function updateActions() {
    const edited=changes();
    dirty=edited.length!==0;
    count.hidden=!dirty || !dialog.showModal;
    count.textContent=dirty?edited.length+(edited.length===1?' osparad':' osparade'):'';
    if (dirty) {
      count.setAttribute('aria-label','Granska osparade ändringar ('+edited.length+')');
      if (saved) saved.hidden=true;
    }
    revert.hidden=!dirty && !undo;
    revert.textContent=undo?'Gör om':'Ångra allt';
    revert.disabled=busy;
    count.disabled=busy;
    for (const b of all('.button-primary')) b.disabled=busy || !dirty;
    form.elements.azck_reset.disabled=busy;
    for (const link of links) {
      const inputs=edited.filter(el=>$(link.hash).contains(el));
      link.classList.toggle('ck-changed',inputs.length>0);
    }
  }
  function preview() {
    const lang=panel==='texter'?editor.value:field('language').value;
    const active=field('enabled').checked;
    $('#ck-inactive').hidden=active;
    demo.classList.toggle('ck-mobile',$('#ck-mobile').checked);
    state.textContent=active?(lang==='nb'?'Norska':'Danska'):'Avstängd';
    state.classList.toggle('ck-attention',!active);
    demo.lang=lang;
    demo.dataset.mode=mode.value;
    demo.dataset.header=field('header').value;
    demo.dataset.space=field('spacing').value;
    const kco=mode.value==='kco', layout=field('kco_layout').value;
    const embeddedSummary=kco && demo.dataset.iframeOnly==='1';
    $('.ck-order').hidden=embeddedSummary;
    demo.dataset.layout=kco?(embeddedSummary?'stack':layout==='native'?demo.dataset.native:layout):field('layout').value;
    for (const n of all('[data-text]')) {
      const input=field('texts]['+lang+']['+n.dataset.text);
      const providerOwned=kco && n.closest('.ck-box');
      n.textContent=providerOwned?input.placeholder:input.value.trim()||input.placeholder;
    }
    $('.ck-terms').textContent=field('texts]['+lang+'][terms').placeholder;
    const hasContact=field('contact_page').value!=='0'||demo.dataset.contact==='1';
    for (const n of all('[data-show]')) {
      const key=n.dataset.show;
      n.hidden=!field(key).checked||(!hasContact && (key==='contact'||key==='help'));
    }
    $('#ck-contact-note').hidden=hasContact||(!field('contact').checked&&!field('help').checked);
    const color=field('accent').value, l=light(color);
    const css=(k,v)=>demo.style.setProperty('--'+k,v);
    css('accent',color);
    css('ink',l>.24?'#132033':l>.179?'#000000':'#ffffff');
    css('rad',Math.max(0,Math.min(24,Number(field('radius').value)))+'px');
    css('kco-radius',Math.max(0,Math.min(24,Number(field('kco][radius_border').value)))+'px');
    for (const input of all('[data-original]')) {
      const [,group,key]=input.name.match(/^azck\[(\w+)\]\[color_(\w+)\]$/);
      css(group+'-'+key,input.value);
    }
    $('#ck-method').textContent=({kco:'Kustom',woo:'•••• 1234',kp:'Klarna',none:''})[mode.value];
    const draft=(mode.value==='kco'||mode.value==='kp') && !field(mode.value+'_style').checked;
    $('#ck-preview-note').textContent=!active?'Azoms design är avstängd. Du ser ett utkast.':
      draft?'Paletten är ett utkast. Egna färger skickas inte till leverantören.':'';
    updateActions();
    checkContrast();
  }
  function show(hash,scroll=false) {
    const current=links.find(a=>a.hash===hash)||links[0];
    if (hash!=='#azck-test') resetConfirm.checked=false;
    panel=current.hash.slice(6);
    form.elements.azck_panel.value=panel;
    jump.value=current.hash;
    for (const link of links) {
      const selected=link===current;
      $(link.hash).hidden=!selected;
      if (selected) link.setAttribute('aria-current','page');
      else link.removeAttribute('aria-current');
    }
    if (panel==='oversikt' || panel==='texter' || panel==='test') mode.value=defaultMode;
    if (panel==='kustom') mode.value='kco';
    if (panel==='klarna') mode.value='kp';
    if (panel==='utseende') mode.value='woo';
    if (panel==='texter') search();
    preview();
    if (scroll) {
      history.replaceState(history.state,'',current.hash);
      const section=$(current.hash), heading=section.querySelector('h2');
      heading.tabIndex=-1;
      heading.focus({preventScroll:true});
      section.scrollIntoView({block:'start'});
    }
  }
  for (const link of all('a[href^="#azck-"]')) link.addEventListener('click',event=>{
    event.preventDefault();
    show(link.hash,true);
  });
  jump.addEventListener('change',()=>show(jump.value,true));
  const aside=$('aside');
  let returnTo, lastField;
  form.addEventListener('focusin',event=>{
    if (event.target.closest('.ck-panel')) lastField=event.target;
  });
  function updateJump() {
    if (!previewJump.offsetWidth) return;
    const label=aside.getBoundingClientRect().top<innerHeight/2?'Tillbaka':'Förhandsvisa';
    if (previewJump.textContent!==label) previewJump.textContent=label;
  }
  previewJump.addEventListener('click',()=>{
    if (aside.getBoundingClientRect().top<innerHeight/2) {
      if (returnTo?.panel===panel) {
        const target=returnTo.field?.offsetWidth?returnTo.field:jump;
        target.focus({preventScroll:true});
        window.scrollTo({top:returnTo.y,behavior:'instant'});
      } else {
        jump.focus({preventScroll:true});
        $(jump.value).scrollIntoView({block:'start'});
      }
    }
    else {
      returnTo={panel,y:window.scrollY,field:lastField};
      mode.focus({preventScroll:true});
      aside.scrollIntoView({block:'start'});
    }
  });
  window.addEventListener('scroll',updateJump,{passive:true});
  window.addEventListener('resize',updateJump);
  form.addEventListener('input',e=>{
    if (e.target===filter || e.target===custom) { search();return; }
    if (controls.includes(e.target)) {
      resetConfirm.checked=false;
      undo=null;
      if (!busy) toast.textContent='';
      if (e.target.closest('.ck-copy')) search();
    }
    if (e.target===field('language')) editor.value=e.target.value;
    if (e.target===field('layout')) mode.value='woo';
    preview();
  });
  form.addEventListener('change',e=>{
    if (e.target===editor) search();
    preview();
  });
  filter.addEventListener('keydown',e=>{ if (e.key==='Enter') e.preventDefault(); });
  for (const b of all('[data-palette]')) {
    b.hidden=false;
    b.addEventListener('click',()=>{
      for (const n of b.closest('section').querySelectorAll('[data-original]')) n.value=n.dataset.original;
      undo=null;
      resetConfirm.checked=false;
      toast.textContent='';
      preview();
    });
  }
  revert.addEventListener('click',()=>{
    const values=undo||initial;
    undo=undo?null:snapshot();
    for (const [el,value] of values) set(el,value);
    resetConfirm.checked=false;
    toast.textContent='';
    error.hidden=true;
    preview();
    search();
    if (revert.hidden) (jump.offsetWidth?jump:$('nav [aria-current]')).focus();
  });
  function displayValue(input,value) {
    if (input.type==='checkbox') return value?'På':'Av';
    if (input.tagName==='SELECT') return Array.from(input.options).find(o=>o.value===value)?.textContent||'–';
    return value||(input.type==='number'?'Värde saknas':'Standardtext');
  }
  function reviewChanges() {
    const list=dialog.querySelector('ul');
    const fields=changes();
    list.replaceChildren();
    if (!fields.length) { dialog.close();return; }
    for (const input of fields) {
      const row=document.createElement('li');
      const edit=document.createElement('button');
      const section=input.closest('.ck-panel');
      const lang=input.closest('[data-lang]')?.dataset.lang;
      const label=input.labels[0];
      const name=label.querySelector('span')?.textContent||label.firstChild.textContent.trim();
      const group=lang?(lang==='nb'?'Norska':'Danska'):links.find(link=>link.hash==='#'+section.id).textContent;
      edit.type='button';
      edit.className='ck-link';
      edit.textContent=group+' · '+name;
      edit.addEventListener('click',()=>{
        dialog.close();
        if (lang) { editor.value=lang;resetSearch(); }
        show('#'+section.id,true);
        input.focus({preventScroll:true});
        input.scrollIntoView({block:'center'});
      });
      const values=document.createElement('div');
      const before=document.createElement('span');
      before.textContent=displayValue(input,initial.get(input));
      values.append(before,' → ',displayValue(input,get(input)));
      const back=document.createElement('button');
      back.type='button';
      back.className='button';
      back.textContent='Ångra';
      back.setAttribute('aria-label','Ångra '+group+' '+name);
      back.addEventListener('click',()=>{
        const index=fields.indexOf(input);
        set(input,initial.get(input));
        input.dispatchEvent(new Event('input',{bubbles:true}));
        reviewChanges();
        if (dialog.open) {
          const buttons=dialog.querySelectorAll('li button.button');
          buttons[Math.min(index,buttons.length-1)].focus();
        }
        else (jump.offsetWidth?jump:$('nav [aria-current]')).focus();
      });
      const box=document.createElement('div');
      box.append(edit,values);
      row.append(box,back);
      list.append(row);
    }
  }
  count.addEventListener('click',()=>{ reviewChanges();dialog.showModal(); });
  dialog.querySelector('#ck-close').addEventListener('click',()=>dialog.close());

  // Receive a canonical baseline from WordPress. Keep edits made while saving in the form.
  async function saveInline() {
    const sent=snapshot(), data=new FormData(form);
    data.set('azck_inline','1');
    busy=true;
    toast.textContent='Sparar…';
    error.hidden=true;
    updateActions();
    const controller=new AbortController();
    const timer=setTimeout(()=>controller.abort(),25000);
    try {
      const response=await fetch(form.action,{method:'POST',body:data,credentials:'same-origin',
        mode:'same-origin',signal:controller.signal,headers:{Accept:'application/json'}});
      if (response.status===403 || (response.redirected && new URL(response.url).pathname.endsWith('/wp-login.php'))) {
        error.textContent='Kontrollera din inloggning i en ny flik. Kopiera dina ändringar innan du laddar om sidan.';
        error.hidden=false;
        return;
      }
      const result=await response.json();
      if (!response.ok || !result.success || !result.data?.version || !result.data?.nonce) {
        if (response.status===409 && typeof result.data?.message==='string') {
          error.textContent=result.data.message;
          error.hidden=false;
          return;
        }
        throw new Error();
      }
      const next=new Map();
      for (const input of controls) {
        const path=input.name.slice(5,-1).split('][');
        const raw=path.reduce((obj,key)=>obj?.[key],result.data.settings);
        if (raw===undefined && path[0]!=='texts') throw new Error();
        const value=input.type==='checkbox'?raw:String(raw??'');
        next.set(input,input.type==='color'?value.toLowerCase():value);
      }
      for (const [input,value] of next) {
        initial.set(input,value);
        if (get(input)===sent.get(input)) set(input,value);
      }
      form.elements.version.value=result.data.version;
      form.elements._wpnonce.value=result.data.nonce;
      resetConfirm.checked=false;
      undo=null;
      if (!changes().length) toast.textContent='Sparat';
      search();
    } catch {
      error.textContent='Det gick inte att bekräfta sparningen. Dina ändringar finns kvar här. Kontrollera anslutningen och försök igen.';
      error.hidden=false;
    } finally {
      clearTimeout(timer);
      busy=false;
      if (toast.textContent==='Sparar…') toast.textContent='';
      preview();
    }
  }
  form.addEventListener('invalid',e=>{
    // Keep the first invalid field visible when several tabs contain errors.
    if (e.target!==form.querySelector(':invalid')) {e.preventDefault();return;}
    const group=e.target.closest('.ck-panel');
    if (group?.hidden) show('#'+group.id,true);
  },true);
  form.addEventListener('submit',e=>{
    if (e.defaultPrevented) return;
    const reset=e.submitter?.name==='azck_reset';
    if (busy || (!reset && !dirty)) { e.preventDefault();return; }
    const invalid=reset?null:checkContrast();
    let target,message;
    if (invalid) {
      show('#azck-'+invalid[0],true);
      target=invalid[1];message=invalid[2].textContent;
    } else if (reset && !form.elements.azck_confirm.checked) {
      target=form.elements.azck_confirm;message='Bekräfta först att du vill återställa alla inställningar.';
    }
    if (target) {
      e.preventDefault();
      target.focus();
      target.setCustomValidity(message);
      target.reportValidity();
      target.setCustomValidity('');
      return;
    }
    // Number inputs can use exponent notation. PHP expects an integer string.
    if (!reset) {
      for (const n of all('input[type=number]')) n.value=String(n.valueAsNumber);
      if (window.fetch && window.AbortController) {
        e.preventDefault();
        saveInline();
        return;
      }
    }
    nativeSubmit=e;
  });
  window.addEventListener('pageshow',e=>{
    nativeSubmit=null;
    if (e.persisted) { resetConfirm.checked=false;preview();search(); }
  });
  window.addEventListener('beforeunload',e=>{
    if ((dirty || busy) && (!nativeSubmit || nativeSubmit.defaultPrevented)) { e.preventDefault();e.returnValue=''; }
  });
  window.addEventListener('keydown',e=>{
    if ((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase()==='s' && !dialog.open) {
      e.preventDefault();
      if (dirty && !busy) form.requestSubmit($('.ck-bar .button-primary'));
    }
  });
  show(location.hash);
  updateJump();
  search();
})();
