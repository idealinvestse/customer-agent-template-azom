// Replace only the progress panel. A user reading another tab, editing a
// selection or confirming an action must not lose their place.
(() => {
  'use strict';
  const notice = document.getElementById('mission-update');
  let panel = document.getElementById('mission-progress');
  let failures = 0;

  const form = document.querySelector('[data-mission-form]');
  if (form) {
    const options = form.querySelector('[data-team-options]');
    const goal = options.querySelector('[name="goal"]');
    const auto = options.querySelector('[name="auto"]');
    const areas = form.querySelector('[data-mission-areas]');
    const site = form.querySelector('[data-project-site]');
    const siteAreas = form.querySelector('[data-site-areas]');
    function updateMode() {
      const team = form.elements.team.value === '1';
      options.hidden = !team;
      goal.disabled = !team;
      goal.required = team;
      auto.disabled = !team;
      areas.disabled = areas.hidden = team && auto.checked;
      if (site && siteAreas) siteAreas.disabled = siteAreas.hidden = !site.value;
      validateAreas(areas);
    }
    const controls = areas.querySelector('[data-area-controls]');
    if (controls) {
      controls.hidden = false;
      controls.addEventListener('click', (event) => {
        const button = event.target.closest('[data-select-areas]');
        if (!button) return;
        const selected = new Set(button.dataset.selectAreas.split(' '));
        areas.querySelectorAll('input[name="groups"]').forEach((box) => {
          box.checked = box.matches(':enabled') && (selected.has('all') || selected.has(box.value));
        });
        validateAreas(areas);
      });
    }
    updateMode();
    form.addEventListener('change', updateMode);
    window.addEventListener('pageshow', updateMode);
  }

  function validateAreas(fieldset) {
    const first = fieldset.querySelector('input[type="checkbox"]');
    const eligible = fieldset.querySelectorAll('input[name="groups"]:enabled');
    const selected = fieldset.querySelectorAll('input[name="groups"]:enabled:checked');
    if (first) first.setCustomValidity(selected.length ? '' : 'Välj minst ett kontrollområde.');
    const count = fieldset.querySelector('[data-area-count]');
    if (count) count.textContent = selected.length + ' av ' + eligible.length + ' valda';
  }
  document.querySelectorAll('[data-mission-areas]').forEach(validateAreas);
  document.addEventListener('change', (event) => {
    const area = event.target.closest('[data-mission-areas]');
    if (area) validateAreas(area);
  });

  // Retain the complete ordered list for non-scripted clients and printing.
  function enableJourneys(root) {
    root.querySelectorAll('[data-journey]').forEach((journey) => {
      const control = journey.querySelector('[data-step-control]');
      const frames = journey.querySelectorAll('[data-journey-frame]');
      if (!control || frames.length < 2) return;
      const slider = control.querySelector('input');
      function showFrame() {
        const chosen = Number(slider.value);
        frames.forEach((frame, i) => { frame.hidden = chosen !== i; });
        slider.setAttribute('aria-valuetext', frames[chosen].querySelector('p').textContent);
      }
      slider.addEventListener('input', showFrame);
      control.hidden = false;
      showFrame();
    });
  }
  function enableFiles(root) {
    const box = root.querySelector('[data-code-files]');
    if (!box) return;
    const fields = box.closest('form').elements;
    const input = box.querySelector('input[type="search"]');
    const status = box.querySelector('[data-file-status]');
    const list = box.querySelector('[data-file-list]');
    const more = box.querySelector('[data-more]');
    const search = box.querySelector('[data-search]');
    let query = '';
    let next = null;
    let version = '';
    let busy = false;

    function paths(key) {
      return fields[key].value.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
    }

    function highlight() {
      const sets = {read: new Set(paths('read')), write: new Set(paths('write'))};
      for (const button of list.querySelectorAll('button')) {
        const on = sets[button.value].has(button.closest('li').dataset.path);
        button.setAttribute('aria-pressed', String(on));
        button.classList.toggle('az-btn-primary', on);
        button.classList.toggle('az-btn-secondary', !on);
      }
    }

    function choose(path, key) {
      const selected = paths(key).includes(path);
      const count = new Set([...paths('write'), ...paths('read')]);
      if (!selected && !count.has(path) && count.size >= 32) {
        status.textContent = 'Välj högst 32 filer totalt.';
        return;
      }
      fields.git_state.value = version;
      box.closest('form').dataset.edited = 'true';
      for (const field of ['write', 'read']) {
        const values = paths(field).filter(p => p !== path);
        if (!selected && field === key) values.push(path);
        fields[field].value = values.join('\n');
      }
      status.textContent = selected ? 'Filvalet togs bort.' :
        (key === 'write' ? 'Filen får ändras.' : 'Filen har lagts till för läsning.');
      highlight();
    }

    function item({path, read_only: readOnly}) {
      const line = document.createElement('li');
      line.className = 'flex flex-wrap items-center gap-2';
      line.dataset.path = path;
      const label = document.createElement('code');
      label.className = 'min-w-0 flex-1 break-all text-xs';
      label.textContent = path;
      line.append(label);
      for (const key of readOnly ? ['read'] : ['read', 'write']) {
        const button = document.createElement('button');
        button.type = 'button';
        button.value = key;
        button.className = 'az-btn-sm';
        button.textContent = key === 'read' ? 'Läs' : 'Ändra';
        button.setAttribute('aria-label', button.textContent + ' ' + path);
        button.addEventListener('click', () => choose(path, key));
        line.append(button);
      }
      return line;
    }

    async function loadFiles(append = false) {
      if (busy) return;
      busy = search.disabled = more.disabled = true;
      status.textContent = 'Hämtar spårade filer…';
      const controller = new AbortController();
      const timeout = window.setTimeout(() => controller.abort(), 15000);
      try {
        if (!append) {
          list.replaceChildren();
          more.hidden = true;
          query = input.value.trim();
        }
        const body = new URLSearchParams({
          _csrf: fields._csrf.value, ticket: fields.ticket.value, query,
          offset: String(append ? next : 0),
        });
        const response = await fetch(box.dataset.codeFiles, {
          method: 'POST', credentials: 'same-origin', mode: 'same-origin', cache: 'no-store',
          redirect: 'error', body, signal: controller.signal,
        });
        const result = await response.json();
        if (!response.ok) {
          status.textContent = result.error || 'Kunde inte läsa Git. Uppdatera sessionen.';
          return;
        }
        const expected = fields.git_state.value || (append ? version : '');
        if (expected && result.git_state !== expected) {
          list.replaceChildren();
          status.textContent = 'Git-versionen har ändrats. Uppdatera sessionen och välj filerna igen.';
          more.hidden = true;
          return;
        }
        version = result.git_state;
        next = result.next_offset;
        more.hidden = next === null;
        list.append(...result.files.map(item));
        highlight();
        status.textContent = result.total ?
          'Visar ' + list.childElementCount + ' av ' + result.total + ' filer.' : 'Inga träffar.';
      } catch {
        status.textContent = 'Kunde inte läsa Git. Försök igen eller ange filerna manuellt.';
      } finally {
        window.clearTimeout(timeout);
        busy = search.disabled = more.disabled = false;
      }
    }

    box.hidden = false;
    box.addEventListener('toggle', () => {
      if (box.open && !version) loadFiles();
    });
    input.addEventListener('keydown', event => {
      if (event.key === 'Enter') {
        event.preventDefault();
        loadFiles();
      }
    });
    search.addEventListener('click', () => loadFiles());
    more.addEventListener('click', () => loadFiles(true));
    fields.read.addEventListener('input', highlight);
    fields.write.addEventListener('input', highlight);
  }

  function enableCollection(root) {
    const choices = [...root.querySelectorAll('input[name="collect"][form="agent-send"]')];
    const label = root.querySelector('[data-agent-submit]');
    const count = root.querySelector('[data-collect-count]');
    if (!choices.length || !label || !count) return;
    const standard = label.textContent;
    function selected() {
      const current = choices.filter(choice => choice.checked);
      choices.forEach(choice => { choice.disabled = !choice.checked && current.length >= 4; });
      count.textContent = current.length + ' av 4 valda';
      label.textContent = !current.length ? standard :
        current.some(choice => choice.hasAttribute('data-await-review')) ?
          'Invänta och granska' : 'Granska tillsammans';
    }
    choices.forEach(choice => choice.addEventListener('change', selected));
    selected();
  }

  function enableAnswers(root) {
    root.querySelectorAll('[data-agent-answer]').forEach(form => {
      const field = form.querySelector('input[name="text"]');
      if (!field) return;
      form.querySelectorAll('[data-fill-answer]').forEach(choice => {
        choice.hidden = false;
        choice.addEventListener('click', () => {
          field.value = choice.textContent;
          field.focus();
        });
      });
    });
  }

  enableAnswers(document);
  enableCollection(document);
  enableFiles(document);
  enableJourneys(document);

  function busy() {
    return document.hidden || panel.contains(document.activeElement) ||
      [...panel.querySelectorAll('[data-follow-up] [name="goal"], [data-agent-answer] [name="text"]')].some(input => input.value.trim()) ||
      panel.querySelector('details[open], [name="collect"]:checked, [data-edited]') ||
      document.querySelector('dialog[open]');
  }

  // A child can finish while the parent is preparing a new code job.
  document.addEventListener('input', event => {
    const form = event.target.closest('form');
    if (form && form.querySelector('#code-goal')) form.dataset.edited = 'true';
  });

  function schedule() {
    if (panel.dataset.pollUrl) {
      window.setTimeout(update, Math.min(30000, 4000 * (2 ** failures)));
    }
  }

  async function update() {
    if (busy()) {
      schedule();
      return;
    }
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 12000);
    try {
      const response = await fetch(panel.dataset.pollUrl, {
        credentials: 'same-origin',
        mode: 'same-origin',
        cache: 'no-store',
        redirect: 'error',
        headers: { 'X-Requested-With': 'XMLHttpRequest' },
        signal: controller.signal,
      });
      if (!response.ok) throw new Error();
      const parsed = new DOMParser().parseFromString(await response.text(), 'text/html');
      const next = parsed.getElementById('mission-progress');
      if (!next) throw new Error();
      if (!busy() && !panel.isEqualNode(next)) {
        panel.replaceWith(next);
        panel = next;
        enableAnswers(panel);
        enableJourneys(panel);
        enableCollection(panel);
        enableFiles(panel);
        panel.querySelectorAll('[data-mission-areas]').forEach(validateAreas);
      }
      failures = 0;
      notice.hidden = true;
    } catch {
      failures += 1;
      notice.hidden = false;
      notice.textContent = 'Kunde inte hämta senaste status. Välj Uppdatera för att försöka igen.';
    } finally {
      window.clearTimeout(timeout);
    }
    if (failures < 4) schedule();
  }

  if (panel && notice) schedule();
})();
