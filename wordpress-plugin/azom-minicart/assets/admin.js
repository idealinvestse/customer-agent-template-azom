(() => {
  'use strict';
  const root = document.getElementById('azmc-admin');
  if (!root) return;
  const form = root.querySelector('form');
  const phrases = JSON.parse(root.querySelector('#azmc-defaults').textContent);
  const field = key => form.elements.namedItem('azmc[' + key + ']');
  const demo = root.querySelector('.mc-demo');
  const empty = root.querySelector('#azmc-demo-empty');
  const state = root.querySelector('#azmc-state');
  const saved = new URLSearchParams(new FormData(form)).toString();
  let dirty = false;
  function preview() {
    const lang = field('lang').value;
    demo.lang = lang;
    root.querySelector('#azmc-lang').textContent = field('lang').selectedOptions[0].textContent;
    state.textContent = field('enabled').checked ? 'Aktiv' : 'Avstängd';
    state.classList.toggle('mc-off', !field('enabled').checked);
    demo.querySelector('[data-empty]').hidden = !empty.checked;
    demo.querySelector('[data-filled]').hidden = empty.checked;
    demo.classList.toggle('mc-compact', field('style').value === 'compact');
    for (const n of demo.querySelectorAll('[data-label]')) {
      const key = n.dataset.label;
      const custom = field('texts][' + lang + '][' + key)?.value.trim();
      n.textContent = custom || phrases[key][lang === 'da' ? 1 : 2];
    }
    for (const n of demo.querySelectorAll('[data-choice]')) {
      const key = n.dataset.choice;
      const forced = key === 'cartLink' && (!field('quantity').checked || !field('remove').checked);
      const unavailable = (key === 'tax' && demo.dataset.tax !== 'included') ||
        (key === 'coupon' && demo.dataset.coupons !== 'on');
      n.hidden = unavailable || (!forced && !field(key).checked);
    }
    const color = field('color').value;
    const luminance = [0.2126,0.7152,0.0722].reduce((sum, weight, i) => {
      const v = parseInt(color.slice(1+i*2,3+i*2),16) / 255;
      return sum + weight * (v <= 0.04045 ? v/12.92 : ((v+0.055)/1.055)**2.4);
    }, 0);
    demo.style.setProperty('--action',color);
    demo.style.setProperty('--on-action',luminance > 0.179 ? '#000' : '#fff');
    dirty = new URLSearchParams(new FormData(form)).toString() !== saved;
    root.querySelector('#azmc-unsaved').textContent = dirty ? 'Du har osparade ändringar.' : '';
  }
  form.addEventListener('input', preview);
  form.addEventListener('change', preview);
  const confirm = form.elements.namedItem('confirm_reset');
  confirm.addEventListener('change', () => confirm.setCustomValidity(''));
  form.addEventListener('submit', e => {
    if (e.submitter?.name === 'do_reset' && !confirm.checked) {
      e.preventDefault();
      confirm.setCustomValidity('Markera rutan för att bekräfta återställningen.');
      confirm.reportValidity();
      confirm.setCustomValidity('');
      return;
    }
    dirty = false;
  });
  window.addEventListener('beforeunload', e => {
    if (dirty) { e.preventDefault(); e.returnValue = ''; }
  });
  preview();
})();
