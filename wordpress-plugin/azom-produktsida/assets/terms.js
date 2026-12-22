// Read the shop's published answers only on demand. No account data, cart or customer input in the request.
export async function answers(url, lang) {
    const source = new URL(url,location.href);
    if (source.origin!==location.origin || source.search || source.hash || !source.pathname.endsWith('/terms-of-use/')) {
        throw new Error('Unsupported terms page');
    }
    const controller = new AbortController();
    const timeout = setTimeout(()=>controller.abort(),6500);
    let markup;
    try {
        const response = await fetch(source.href, {
            credentials:'omit',redirect:'error',referrerPolicy:'no-referrer',signal:controller.signal
        });
        if (!response.ok || !response.headers.get('content-type')?.includes('text/html')) throw new Error('Missing terms');
        markup = await response.text();
    } finally { clearTimeout(timeout); }
    if (markup.length>2000000) throw new Error('Unexpected page');
    // Keep resources and scripts inert. Only text nodes from the two known FAQ sections leave the template.
    const page = document.createElement('template');
    page.innerHTML = markup;
    const headings = [...page.content.querySelectorAll('.terms-container h2.terms-head')];
    const sections = lang==='nb' ? [/^1\.\s*frakt\b/i,/^2\.\s*retur/i] : [/^1\.\s*fragt\b/i,/^2\.\s*retur/i];
    const result = document.createElement('div');
    result.className = 'azp-terms-answers';
    for (const section of sections) {
        const title = headings.find(h=>section.test(h.textContent.trim()));
        const list = title?.nextElementSibling;
        if (!list?.classList.contains('faq01_container')) throw new Error('Missing FAQ');
        const heading = document.createElement('h4');
        heading.textContent = title.textContent.trim().replace(/^\d+\.\s*/,'');
        result.append(heading);
        const rows = [...list.querySelectorAll('.faq01_click_wrap')];
        if (!rows.length || rows.length>10) throw new Error('Incomplete FAQ');
        for (const row of rows) {
            const details = document.createElement('details');
            const summary = document.createElement('summary');
            summary.textContent = row.querySelector('h3')?.textContent.trim() || '';
            if (!summary.textContent) throw new Error('Missing question');
            details.append(summary);
            for (const paragraph of row.querySelectorAll('.faq01-comment p')) {
                for (const node of paragraph.querySelectorAll('script,style,svg,noscript,template')) node.remove();
                for (const link of paragraph.querySelectorAll('a')) {
                    if (/^(?:hjælpecenter|hjelpesenter)$/i.test(link.textContent.trim())) link.remove();
                }
                for (const br of paragraph.querySelectorAll('br')) br.replaceWith('\n');
                const text = paragraph.textContent.trim();
                if (!text) continue;
                const p = document.createElement('p');
                p.textContent = text;
                details.append(p);
            }
            if (details.children.length<2) throw new Error('Missing answer');
            result.append(details);
        }
    }
    result.querySelector('details').open = true;
    return result;
}
