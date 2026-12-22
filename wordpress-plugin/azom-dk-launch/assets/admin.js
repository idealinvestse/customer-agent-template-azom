(() => {
    'use strict';
    const form = document.getElementById('azl-form');
    if (!form) return;
    const find = id => document.getElementById('azl-' + id);
    const get = key => find(key).value.trim();
    const confirmInput = find('confirmed');
    const publish = form.querySelector('button[value="publish"]');
    const initial = () => JSON.stringify([...new FormData(form)].filter(([k]) => k.startsWith('profile[')));
    const baseline = initial();

    function preview() {
        const mode = form.querySelector('input[name="profile[mode]"]:checked')?.value || 'keep';
        const country = get('country');
        const company = form.querySelector('input[value="company"]');
        company.disabled = country !== 'DK' && mode !== 'company';
        find('address').hidden = mode !== 'separate';
        const postcode = (country === 'DK' || country === 'NO')
            ? get('postcode').replace(/ /g, '')
            : get('postcode');
        const lines = [
            get('name') || 'Virksomhedens navn',
            get('number') ? (country === 'DK' ? 'CVR ' : 'Reg.nr. ') + get('number') : '',
            get('street'), get('street2'), (postcode + ' ' + get('city')).trim(),
            country ? (find('country').selectedOptions[0]?.textContent || '') : '',
            get('vat') ? 'Momsnr. ' + get('vat').toUpperCase().replace(/ /g, '') : ''
        ];
        find('lines').textContent = lines.filter(Boolean).join('\n');
        find('mail').textContent = get('email');
        const courier = mode === 'company' && country !== 'DK';
        const impact = find('impact');
        impact.hidden = false;
        impact.textContent = courier
            ? 'Välj en separat dansk butiksadress eller behåll nuvarande adress för ett bolag utanför Danmark.'
            : (mode === 'keep' ? 'Butiksadressen behålls.' : 'Butiksadressen uppdateras.')
            + (find('invoice')?.checked ? ' PDF-uppgifterna uppdateras.' : '');
        publish.disabled = courier || !confirmInput.checked;
        find('dirty').hidden = initial() === baseline;
    }

    function changed(event) {
        if (event.target !== confirmInput) confirmInput.checked = false;
        preview();
    }

    form.addEventListener('input', changed);
    form.addEventListener('change', changed);
    form.addEventListener('submit', event => {
        if (event.submitter?.value === 'discard' && !window.confirm('Ta bort det sparade utkastet och återgå till publicerade uppgifter?')) {
            event.preventDefault();
        }
    });
    window.addEventListener('pageshow', () => {
        confirmInput.checked = false;
        preview();
    });
    preview();
    find('alert')?.focus();
})();
