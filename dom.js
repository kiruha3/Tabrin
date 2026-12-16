({query, offset, limit, target, accessStatuses}) => {
    const status = accessStatuses ? performance.getEntriesByType('navigation')[0]?.responseStatus : undefined;
    if (accessStatuses?.includes(status)) return {snapshot:{http_status:status}};
    const normalize = value => String(value ?? '').replace(/\s+/g, ' ').trim();
    const short = (value, limit = 160) => normalize(value).slice(0, limit);
    const controlRoles = ['button', 'link', 'checkbox', 'radio', 'tab', 'menuitem', 'menuitemcheckbox',
        'menuitemradio', 'switch', 'searchbox', 'textbox', 'spinbutton', 'combobox', 'listbox', 'option', 'slider', 'treeitem'];
    const native = 'a[href],button,input:not([type=hidden]),textarea,select,summary,[contenteditable=true]';
    const sortableHeader = '.ag-header-cell-sortable[role=columnheader]';
    const gridCheckbox = '.ag-selection-checkbox .ag-checkbox-input-wrapper';
    const gridSelectionLabel = /^(?:Нажмите ПРОБЕЛ, чтобы (?:выбрать эту строку|отменить выбор этой строки)|Press SPACE to (?:select|deselect) this row)\.?$/i;
    const dreamDocs = location.origin === 'https://doca.dreamdocs.ru' && /^\/project\/[^/]+\//.test(location.pathname);
    const projectButtons = [
        '.header-button:has(> .hint)', '.header-button:has(> .hint-body)', '.header-button.js-filter-trigger',
        '.js-upload-modal-trigger.addDocumentToProject', '.agGrid_modal_upload-DragAndDrop .uploadBtn',
        '.js-load-btn', '.js-load-link'
    ].join(',');
    const controls = [native, sortableHeader, gridCheckbox, ...controlRoles.map(role => `[role~="${role}"]`),
        ...(dreamDocs ? [projectButtons] : [])].join(',');
    const roleOf = el => {
        if (el.matches(gridCheckbox)) return 'checkbox';
        const role = normalize(el.getAttribute('role')).split(' ')[0];
        if (role) return role;
        if (el.matches('button,summary,input[type=button],input[type=submit],input[type=reset],input[type=image]')) return 'button';
        if (el.matches('a[href]')) return 'link';
        if (el.matches('select')) return el.multiple || el.size > 1 ? 'listbox' : 'combobox';
        if (el.matches('input[type=file]') || (dreamDocs && el.matches(projectButtons))) return 'button';
        if (el.matches('input[type=checkbox],input[type=radio],input[type=range],input[type=number],input[type=search]')) {
            return {checkbox:'checkbox', radio:'radio', range:'slider', number:'spinbutton', search:'searchbox'}[el.type];
        }
        return 'textbox';
    };
    const visible = el => el.checkVisibility({opacityProperty:true, visibilityProperty:true}) &&
        !el.closest('[aria-hidden=true]') && el.getClientRects().length > 0;
    const disabled = el => el.matches(':disabled') || !!el.closest('[aria-disabled=true],[inert]') ||
        (dreamDocs && !!el.closest('.header-button-disabled,.new_btn.disabled'));
    const labelText = (el, own = false) => {
        if (!el || el.matches('input,textarea,select,[contenteditable=true],script,style,[hidden],[aria-hidden=true]')) return '';
        return Array.from(el.childNodes).map(node => {
            if (node.nodeType === Node.TEXT_NODE) return node.textContent;
            if (node.nodeType !== Node.ELEMENT_NODE || (own && node.matches(controls))) return '';
            return labelText(node, own);
        }).join('');
    };
    const gridRowLink = row => row?.querySelector('[col-id=name] a[href]');
    const nameOf = el => {
        if (dreamDocs && el.matches('.js-load-btn')) return 'Выгрузить результат';
        if (el.matches(gridCheckbox)) {
            const link = gridRowLink(el.closest('[role=row]'));
            if (link) return 'Выбрать ' + nameOf(link);
        }
        const references = normalize(el.getAttribute('aria-labelledby')).split(' ')
            .map(id => labelText(document.getElementById(id))).join(' ');
        const labels = Array.from(el.labels || [], label => labelText(label)).join(' ');
        const buttonValue = el.matches('input[type=button],input[type=submit],input[type=reset]') ? el.getAttribute('value') : '';
        return [el.getAttribute('aria-label'), references, labels, labelText(el, true), buttonValue,
            el.getAttribute('placeholder'), el.getAttribute('title')].map(normalize).find(Boolean) || '';
    };
    const regionOf = el => {
        const region = el.closest('form,nav,main,section,fieldset,[role=region]');
        return region && (region.getAttribute('aria-label') ||
            labelText(region.querySelector(':scope > legend,:scope > h1,:scope > h2,:scope > h3')));
    };
    const rowOf = el => {
        const row = el.closest('tr,[role=row]');
        const documentLink = gridRowLink(row);
        return documentLink ? nameOf(documentLink) : row && (row.getAttribute('aria-label') ||
            labelText(row.querySelector(':scope > th,:scope > td,:scope > [role=rowheader],:scope > [role=cell]'), true));
    };
    const matchesLegacyRow = (el, expected) => {
        const row = el.closest('[role=row]');
        return !!gridRowLink(row) && gridSelectionLabel.test(expected) &&
            gridSelectionLabel.test(normalize(row.getAttribute('aria-label')));
    };
    const trackerKb = location.origin === 'https://tracker.slsoft.ru' && /^\/w\/[^/]+\/kb(?:\/|$)/.test(location.pathname);
    const trackerArrow = '.tree-node > .node-item[role=button] .toggle-arrow';
    const ariaArrow = '[role=treeitem] button[aria-expanded], [role=treeitem] [role=button][aria-expanded]';
    const candidates = [controls, ariaArrow, ...(trackerKb ? [trackerArrow] : [])].join(',');
    const treeToggle = el => {
        if (el.matches(ariaArrow)) {
            return {owner:el.closest('[role=treeitem]'), expanded:el.getAttribute('aria-expanded') === 'true'};
        }
        if (!trackerKb || !el.matches(trackerArrow)) return null;
        const icon = el.querySelector(':scope > svg.lucide-chevron-right');
        if (!icon) return null;
        return {owner:el.closest('.node-item[role=button]'), expanded:icon.classList.contains('rotate-90')};
    };
    const isControl = el => el.matches(controls) || !!treeToggle(el);
    const hitBelongsTo = (el, {x,y}) => {
        for (let node = document.elementFromPoint(x,y); node; node = node.parentElement) {
            if (node === el) return true;
            if (isControl(node) && visible(node)) break;
        }
        return false;
    };
    const clickCenter = el => {
        const rect = el.getBoundingClientRect();
        const left = Math.max(0, rect.left), right = Math.min(innerWidth, rect.right);
        const top = Math.max(0, rect.top), bottom = Math.min(innerHeight, rect.bottom);
        if (right <= left || bottom <= top) return null;
        return {x:(left + right) / 2, y:(top + bottom) / 2};
    };
    const center = el => {
        const point = clickCenter(el);
        return !point ? 'offscreen' : hitBelongsTo(el,point) ? 'ready' : 'blocked';
    };
    const dialogs = [...document.querySelectorAll('dialog:modal,[role=dialog][aria-modal=true],[role=alertdialog]')].filter(visible);
    const dialog = dialogs.find(item => item.contains(document.activeElement)) ?? dialogs.at(-1);
    const scope = dialog || document;
    const loading = document.readyState === 'loading' || [...scope.querySelectorAll('[aria-busy=true]')].some(visible) ||
        (dreamDocs && [...scope.querySelectorAll('.loading-docs.js-active')].some(visible));
    const elements = [];
    const targets = [];
    targets.document = document;
    const viewport = {width:innerWidth,height:innerHeight,dpr:devicePixelRatio};
    const snapshotUrl = location.href;
    const activeElement = document.activeElement;
    let focused = activeElement === document.body || !activeElement ? null : {};
    const secretField = (el, name) => el.type === 'password' || (el.matches('input,textarea,[contenteditable=true]') &&
        [el.autocomplete, el.id, el.getAttribute('name'), el.getAttribute('placeholder'), name].some(value =>
            /password|passphrase|парол[ья]|одноразов|код подтверждения|\bone-time-code\b|\botp\b|api[ _-]?key|access[ _-]?token/i.test(value ?? '')));
    targets.isCurrent = () => document === targets.document && location.href === snapshotUrl &&
        innerWidth === viewport.width && innerHeight === viewport.height && devicePixelRatio === viewport.dpr;
    targets.focusIsCurrent = () => activeElement === document.activeElement;
    const needle = normalize(query).toLocaleLowerCase();
    let total = 0;
    for (const el of scope.querySelectorAll(candidates)) {
        if (!visible(el)) continue;
        const toggle = treeToggle(el);
        if (!toggle && !el.matches(controls)) continue;
        const role = toggle ? 'button' : roleOf(el);
        const ownerName = toggle && nameOf(toggle.owner);
        if (toggle && !ownerName) continue;
        const name = toggle ? `${toggle.expanded ? 'Свернуть' : 'Раскрыть'} ${ownerName}` : nameOf(el);
        const item = {role, name:short(name)};
        if (toggle) {
            item.kind = 'tree_toggle';
            item.node = short(ownerName);
            item.expanded = toggle.expanded;
        }
        const region = short(regionOf(el), 80), row = short(rowOf(el), 80);
        if (region) item.region = region;
        if (row) item.row = row;
        const testId = short(el.getAttribute('data-testid'));
        if (testId) item.test_id = testId;
        if (el === activeElement && !secretField(el, name)) {
            focused = {...item};
            delete focused.expanded;
        }
        if (needle && ![role, name, region, row].join(' ').toLocaleLowerCase().includes(needle)) continue;
        if (target && Object.entries(target).some(([field, value]) => item[field] !== value &&
            !(field === 'row' && matchesLegacyRow(el, value)))) continue;
        const index = total++;
        if (index < offset || elements.length >= limit) continue;
        const status = disabled(el) ? 'disabled' : center(el);
        item.id = 'e' + (elements.length + 1);
        item.actionable = status === 'ready';
        if (!item.actionable) item.state = status;
        if (el === document.activeElement) item.focused = true;
        if (el.readOnly || el.getAttribute('aria-readonly') === 'true') item.readonly = true;
        if (secretField(el, name)) item.masked = true;
        if (el.type === 'file') item.file_input = true;
        if (el.matches('input[type=checkbox],input[type=radio]')) item.checked = el.checked;
        if (el.matches(gridCheckbox)) item.checked = !!el.querySelector('input[type=checkbox]')?.checked;
        if (el.hasAttribute('aria-checked')) item.checked = el.getAttribute('aria-checked');
        if (!toggle && el.hasAttribute('aria-expanded')) item.expanded = el.getAttribute('aria-expanded') === 'true';
        if (el.hasAttribute('aria-selected')) item.selected = el.getAttribute('aria-selected') === 'true';
        if (el.matches(sortableHeader)) item.sort = el.getAttribute('aria-sort') || 'none';
        if (el.matches('select')) item.options = Array.from(el.options).slice(0, 20).map(option => ({
            value:option.value, name:short(option.label), selected:option.selected,
            disabled:option.disabled || !!option.closest('optgroup:disabled')
        }));
        const identity = () => JSON.stringify([el.tagName, roleOf(el), nameOf(el), el.getAttribute('href'),
            el.getAttribute('type'), el.getAttribute('name'), el.getAttribute('aria-expanded'), rowOf(el), regionOf(el),
            el.getAttribute('aria-checked'), el.getAttribute('aria-selected'), el.checked ?? null,
            el.getAttribute('aria-sort'), el.getAttribute('data-testid')]);
        const fingerprint = identity();
        elements.push(item);
        targets.push({el, point:() => clickCenter(el), validate:(point) => {
            if (!targets.isCurrent()) return 'stale_snapshot';
            if (!el.isConnected || fingerprint !== identity()) return 'target_changed';
            if (toggle) {
                const current = treeToggle(el);
                if (!current || current.owner !== toggle.owner || nameOf(current.owner) !== ownerName || current.expanded !== toggle.expanded) {
                    return 'target_changed';
                }
            }
            if (!visible(el) || disabled(el)) return 'target_blocked';
            const activeDialogs = [...document.querySelectorAll('dialog:modal,[role=dialog][aria-modal=true],[role=alertdialog]')].filter(visible);
            const active = activeDialogs.find(item => item.contains(document.activeElement)) ?? activeDialogs.at(-1);
            if (active && !active.contains(el)) return 'target_blocked';
            const state = point ? (hitBelongsTo(el,point) ? 'ready' : 'blocked') : center(el);
            return state === 'ready' ? null : state;
        }});
    }
    const snippets = (selectors, max) => Array.from(scope.querySelectorAll(selectors)).filter(visible)
        .slice(0, max).map(el => short(labelText(el), 240)).filter(Boolean);
    return {snapshot:{url:snapshotUrl,viewport,http_status:status,title:short(document.title),dialog:dialog ? short(nameOf(dialog) || 'Диалог') : null,
        headings:snippets('h1,h2,h3,[role=heading]', 8), messages:snippets('[role=status],[role=alert],output', 6),
        focused, loading, elements, total, next_offset:offset + elements.length < total ? offset + elements.length : null}, targets};
}
