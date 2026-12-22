(() => {
  'use strict';
  const root=document.getElementById('azc-admin');
  if (!root) return;
  const $=sel=>root.querySelector(sel);
  const form=$('form'), demo=$('#ac-demo'), empty=$('#ac-empty'), rows=$('#ac-rows');
  const field=key=>form.elements.namedItem('azc['+key+']');
  const snapshot=()=>new URLSearchParams(new FormData(form)).toString();
  const saved=snapshot();
  const initialRows=rows.cloneNode(true);
  const filter=$('#ac-filter');
  const words=[...root.querySelectorAll('.ac-words')];
  const add=$('#ac-add');
  const problem=$('#ac-pair-error');
  let dirty=false;

  function search() {
    const query=filter.value.trim().toLocaleLowerCase('sv');
    let hits=0;
    for (const group of words) {
      let found=0;
      for (const label of group.querySelectorAll('label')) {
        const input=label.querySelector('input');
        const text=[label.textContent,input.value,input.placeholder].join(' ').toLocaleLowerCase('sv');
        label.hidden=!!query && !text.includes(query);
        if (!label.hidden) found++;
      }
      hits+=found;
      group.hidden=!found;
      group.open=query ? found>0 : group.dataset.lang===field('language').value;
    }
    $('#ac-hits').textContent=query ? (hits ? hits+(hits===1?' träff':' träffar') : 'Inga träffar. Prova ett annat sökord.') : '';
  }
  $('#ac-search').hidden=false;
  filter.addEventListener('input',search);
  filter.addEventListener('keydown',e=>{ if (e.key==='Enter') e.preventDefault(); });
  const sections=[...root.querySelectorAll('.ac-toolbar nav a')];
  const jump=document.createElement('select');
  jump.id='ac-jump';
  jump.setAttribute('aria-label','Gå till avsnitt');
  jump.add(new Option('Gå till avsnitt…',''));
  for (const link of sections) jump.add(new Option(link.textContent,link.hash));
  jump.addEventListener('change',()=>{
    if (!jump.value) return;
    const target=$(jump.value);
    target.tabIndex=-1;
    target.focus({preventScroll:true});
    target.scrollIntoView({block:'start'});
    jump.value='';
  });
  $('.ac-toolbar nav').after(jump);
  function highlight() {
    const active=sections.filter(link=>{
      const target=$(link.hash);
      return target && getComputedStyle(target).position!=='sticky' && target.getBoundingClientRect().top<=190;
    }).pop() || sections[0];
    for (const link of sections) {
      if (link===active) link.setAttribute('aria-current','location');
      else link.removeAttribute('aria-current');
    }
  }
  window.addEventListener('scroll',highlight,{passive:true});
  highlight();

  function checkPairs(report=false) {
    const seen=new Set();
    let bad=null, message='';
    for (const row of rows.children) {
      const [from,to,omit]=row.querySelectorAll('input');
      if (omit.checked || (!from.value.trim() && !to.value.trim())) continue;
      const id=input=>input.value.trim().match(/^([1-9]\d*)(?:\s+·\s+.*)?$/u)?.[1];
      const a=id(from), b=id(to);
      if (!a || !b) {
        bad=!a ? from : to;
        message='Välj båda produkterna i listan eller ange deras ID.';
      } else if (a===b || seen.has(a+'-'+b)) {
        bad=to;
        message=a===b ? 'Välj ett annat tillbehör än huvudprodukten.' : 'Den här kopplingen finns redan.';
      } else seen.add(a+'-'+b);
      if (bad) break;
    }
    $('#ac-pair-count').textContent=seen.size;
    add.disabled=rows.childElementCount>=41;
    if (seen.size>40) { bad=rows.lastElementChild.querySelector('input');message='Markera en koppling för borttagning innan du sparar fler.'; }
    problem.hidden=!bad;
    problem.textContent=message;
    if (report && bad) {
      bad.focus();
      bad.setCustomValidity(message);
      bad.reportValidity();
      bad.setCustomValidity('');
    }
    return !bad;
  }

  function preview() {
    const lang=field('language').value;
    const active=field('enabled').checked;
    demo.lang=lang;
    $('#ac-state').textContent=active?field('language').selectedOptions[0].textContent:'Avstängd';
    $('#ac-state').classList.toggle('ac-off',!active);
    $('[data-empty]').hidden=!empty.checked;
    $('[data-full]').hidden=empty.checked;
    demo.classList.toggle('ac-compact',field('layout').value==='compact');
    $('#ac-manual').hidden=field('auto').checked;
    const codes=field('codes').checked && demo.dataset.coupon==='1';
    $('#ac-demo-code').hidden=!codes || field('coupon').value!=='open';
    field('coupon').closest('label').hidden=!codes;
    field('limit').closest('label').hidden=!field('extras').checked;
    for (const n of demo.querySelectorAll('[data-text]')) {
      const input=field('texts]['+lang+']['+n.dataset.text);
      n.textContent=input.value.trim()||input.placeholder;
    }
    for (const n of demo.querySelectorAll('[data-show]')) {
      n.hidden=!field(n.dataset.show).checked || (n.dataset.show==='codes' && demo.dataset.coupon==='0');
    }
    const color={brand:'#a8d84f',dark:'#222b39',custom:field('color').value}[field('button').value];
    const l=[.2126,.7152,.0722].reduce((sum,k,i)=>{
      const x=parseInt(color.slice(1+i*2,3+i*2),16)/255;
      return sum+k*(x<=.04045?x/12.92:((x+.055)/1.055)**2.4);
    },0);
    demo.style.setProperty('--ac-color',color);
    demo.style.setProperty('--ac-ink',l>.23?'#101722':l>.179?'#000':'#fff');
    demo.style.setProperty('--ac-radius',Math.min(26,Math.max(0,Number(field('radius').value)))+'px');
    dirty=snapshot()!==saved;
    $('#ac-revert').hidden=!dirty;
    checkPairs();
    $('#ac-dirty').textContent=dirty?'Du har osparade ändringar.':'';
  }
  form.addEventListener('input',e=>{
    if (e.target===field('color')) field('button').value='custom';
    if (e.target===filter) return;
    preview();
  });
  form.addEventListener('change',e=>{
    if (e.target===field('language')) {
      filter.value='';
      search();
    }
    preview();
  });
  $('#ac-revert').addEventListener('click',()=>{
    form.reset();
    rows.replaceChildren(...initialRows.cloneNode(true).children);
    search();
    preview();
    field('language').focus();
  });
  add.addEventListener('click',()=>{
    const row=rows.lastElementChild.cloneNode(true);
    for (const input of row.querySelectorAll('input')) {
      input.name=input.name.replace(/\[relations\]\[\d+\]/,'[relations]['+rows.childElementCount+']');
      if (input.type==='checkbox') input.checked=false;
      else input.value='';
    }
    rows.append(row);
    row.querySelector('input').focus();
    preview();
  });
  form.addEventListener('submit',e=>{
    const confirm=form.elements.namedItem('azc_confirm');
    if (e.submitter?.name!=='azc_reset' && !checkPairs(true)) { e.preventDefault();return; }
    if (e.submitter?.name==='azc_reset' && !confirm.checked) {
      e.preventDefault();
      confirm.setCustomValidity('Bekräfta först att du vill återställa alla inställningar.');
      confirm.reportValidity();
      confirm.setCustomValidity('');
      return;
    }
    dirty=false;
  });
  window.addEventListener('beforeunload',e=>{
    if (dirty) { e.preventDefault(); e.returnValue=''; }
  });
  preview();
})();
