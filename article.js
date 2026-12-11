({targets, url, offset, limit}) => {
    if (!targets.isCurrent() || location.href !== url) return {error:'stale_snapshot'};

    const hidden = '[hidden],[inert],[aria-hidden=true]';
    const ignored = [hidden, 'form', 'input', 'textarea', 'select', 'button', '[role=toolbar]',
        '[role=textbox]', '[role=searchbox]', '[contenteditable]:not([contenteditable=false])',
        'nav', 'aside', 'script', 'style', 'template', 'svg'].join(',');
    const visible = el => !el.closest(hidden) && el.checkVisibility({opacityProperty:true,visibilityProperty:true});
    const activeDialogs = [...document.querySelectorAll('dialog:modal,[role=dialog][aria-modal=true],[role=alertdialog]')].filter(visible);
    const dialog = activeDialogs.find(el => el.contains(document.activeElement)) ?? activeDialogs.at(-1);
    const scope = dialog || document;
    const trackerKb = location.origin === 'https://tracker.slsoft.ru' && /^\/w\/[^/]+\/kb\/[^/]+/.test(location.pathname);
    const rootSelector = trackerKb ? '.knowledge-base-view .kb-article-container .kb-article-content' : 'article,[role=article]';
    const roots = [...scope.querySelectorAll(rootSelector)].filter(el => visible(el) &&
        (trackerKb ? !el.parentElement.closest(ignored) : !el.closest(ignored)));
    if (roots.length !== 1) return {error:roots.length ? 'article_ambiguous' : 'article_unavailable'};

    const root = roots[0];
    const titleScope = trackerKb ? root.closest('.kb-article-container') : root;
    const titleNode = [...titleScope.querySelectorAll(trackerKb ? '.app-detail-title' : 'h1,h2,[role=heading]')]
        .find(el => visible(el) && !el.closest(ignored));
    const block = 'address,blockquote,dd,div,dl,dt,figcaption,figure,h1,h2,h3,h4,h5,h6,li,ol,p,pre,section,table,tr,ul';
    const readText = (element, exclude = null) => {
        if (!element) return '';
        const blocks = [];
        let line = '';
        const flush = () => {
            if (line.trim()) blocks.push(line.replace(/[^\S\n]+/g,' ').trim());
            line = '';
        };
        const visit = node => {
            if (node.nodeType === Node.TEXT_NODE) {
                line += node.textContent.replace(/\s+/g,' ');
                return;
            }
            if (node.nodeType !== Node.ELEMENT_NODE || node === exclude || node.matches(ignored) || !visible(node)) return;
            if (node.matches('br')) {
                line += '\n';
                return;
            }
            const separate = node.matches(block);
            if (separate) flush();
            if (node.matches('td,th') && line.trim()) line += ' | ';
            for (const child of node.childNodes) visit(child);
            if (separate) flush();
        };
        for (const child of element.childNodes) visit(child);
        flush();
        return blocks.join('\n\n');
    };
    const title = readText(titleNode).replace(/\s+/g,' ').slice(0, 160);
    const characters = Array.from(readText(root, titleNode));
    const end = Math.min(characters.length, offset + limit);
    return {title, text:characters.slice(offset,end).join(''), total_chars:characters.length,
        offset, next_offset:end < characters.length ? end : null};
}
