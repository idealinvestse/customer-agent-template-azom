(() => {
    'use strict';
    const root = document.querySelector('.azdk-admin');
    if (!root) return;
    const input = root.querySelector('#azdk-lookup');
    if (!input) return;
    const note = root.querySelector('#azdk-n');
    const normalize = value => value.toLocaleLowerCase('da-DK').normalize('NFD')
        .replace(/[\u0300-\u036f]/g, '').replace(/ø/g, 'o').replace(/æ/g, 'ae');
    const rows = Array.from(root.querySelectorAll('tbody tr'), row => [row, normalize(row.textContent)]);
    const filter = () => {
        const words = normalize(input.value).trim().split(/\s+/);
        let matches = 0;
        for (const [row, text] of rows) {
            row.hidden = !words.every(term => text.includes(term));
            if (!row.hidden) matches++;
        }
        note.textContent = matches + ' af ' + rows.length + ' produkter';
    };
    input.closest('.azdk-search').hidden = false;
    input.addEventListener('input', filter);
    filter();
})();
