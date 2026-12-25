function node(tag, text, className) {
    const element = document.createElement(tag);
    if (text != null) element.textContent = text;
    if (className) element.className = className;
    return element;
}

function elementList(items, total) {
    const list = node('div', null, 'elements');
    const count = total > items.length ? items.length + ' из ' + total : items.length;
    list.append(node('h3', 'Элементы · ' + count));
    const states = {disabled:'Отключён', offscreen:'Вне экрана', covered:'Перекрыт', obscured:'Перекрыт'};
    for (const item of items) {
        const row = node('div', null, 'element');
        const title = node('div', item.name || item.test_id || 'Без названия', 'name');
        const info = [item.region, item.row, item.name && item.test_id];
        if (item.width && item.height) info.push(item.width + ' × ' + item.height);
        if (item.options) info.push(item.options.map(o => (o.selected ? '✓ ' : '') + o.name).join(' · '));
        if (info.some(Boolean)) title.append(node('small', info.filter(Boolean).join(' · ')));
        const labels = node('div', null, 'labels');
        const available = item.actionable ?? item.enabled;
        const state = states[item.state] || item.state || (available ? 'Доступен' : 'Недоступен');
        labels.append(node('span', state, available ? 'ready' : 'blocked'));
        if (item.masked) labels.append(node('span', 'Скрытый ввод'));
        if (item.readonly) labels.append(node('span', 'Только чтение'));
        if (item.focused) labels.append(node('span', 'В фокусе'));
        if (item.checked != null) labels.append(node('span', 'checked = ' + item.checked));
        if (item.selected != null) labels.append(node('span', item.selected ? 'Выбран' : 'Не выбран'));
        if (item.expanded != null) labels.append(node('span', item.expanded ? 'Раскрыт' : 'Свёрнут'));
        row.append(node('code', item.id || '–', 'id'), title, node('code', item.role), labels);
        list.append(row);
    }
    return list;
}

function summary(data) {
    const view = document.createDocumentFragment();
    const snapshot = data.snapshot || data;
    const error = data.error || data.detail || data.snapshot_error;
    if (error) {
        const step = data.failed_step ? 'Шаг ' + data.failed_step + ' · ' : '';
        view.append(node('p', step + (error.message || error.code || error), 'error'));
    }
    if (snapshot.title) view.append(node('h2', snapshot.title));
    if (snapshot.url) view.append(node('div', snapshot.url, 'url'));
    if (snapshot.headings?.length) view.append(node('p', snapshot.headings.join(' · ')));
    if (snapshot.dialog) view.append(node('p', 'Диалог · ' + snapshot.dialog, 'notice'));
    for (const message of snapshot.messages || []) view.append(node('p', message, 'notice'));
    if (snapshot.text != null) view.append(node('pre', snapshot.text, 'text'));
    if (snapshot.elements) view.append(elementList(snapshot.elements, snapshot.total));
    for (const [index, step] of (data.steps || []).entries()) {
        const line = node('div', null, 'step');
        line.append(node('span', index + 1 + '. ' + step.action), node('small', step.ms + ' мс'));
        view.append(line);
        if (step.source && step.client_point) {
            const source = {dexter:'Dexter', sample:'Образец', uia:'Windows UI Automation'}[step.source];
            const action = step.verified ? 'Клик подтверждён' : 'Без нажатия';
            view.append(node('p', [source, action, step.client_point.join(', ') + ' px'].join(' · '), 'notice'));
            if (step.frames) view.append(node('small', 'Проверено кадров: ' + step.frames + ' · до ' + step.fps_limit + ' кадр/с'));
            if (step.stream) {
                if (step.discarded_prediction) view.append(node('p', 'Цель изменилась. Dexter уточнил позицию до нажатия. Общее время поиска ' + step.stream_elapsed_ms + ' мс.'));
                view.append(node('p', 'Поток Dexter · ' + step.stream_frames + ' кадров · ' + step.stream_fps + ' кадр/с · изменений ' + step.stream_changes));
                view.append(node('small', 'Наблюдений SDK: ' + step.sdk_observations + ' · ответов модели: ' + step.model_read_ids.length + ' · кадр нажатия №' + step.press_frame_id));
            }
            view.append(node('small', 'Захват ' + step.capture_ms + ' мс · Поиск ' + step.locate_ms + ' мс · Проверка ' + step.check_ms + ' мс'));
            if (step.first_command_ms != null) {
                view.append(node('p', 'Dexter · первая команда ' + step.first_command_ms + ' мс · виртуальное нажатие ' + step.virtual_press_ms + ' мс · решение ' + step.prediction_ms + ' мс'));
            }
            if (step.sent_ms != null) {
                view.append(node('p', 'До отправки клика ' + step.sent_ms + ' мс · ожидание результата ' + step.confirm_ms + ' мс'));
            }
        }
        for (const win of step.windows || []) {
            view.append(node('p', [win.hwnd, win.app, win.title, win.active ? 'В фокусе' : ''].filter(Boolean).join(' · ')));
        }
        if (step.elements) view.append(elementList(step.elements));
        if (step.text != null) view.append(node('pre', step.text, 'text'));
        if (step.more) view.append(node('small', 'Показана только полученная часть данных.'));
    }
    if (!view.childNodes.length) view.append(node('pre', JSON.stringify(data, null, 2)));
    return view;
}

const template = document.createElement('template');
template.innerHTML = `
<style>
:host{display:block;color:#172e2b;font:15px/1.5 system-ui,sans-serif;container-type:inline-size}
:host([hidden]),[hidden]{display:none!important}
*{box-sizing:border-box;overflow-wrap:anywhere}
article{border:1px solid #dce7e1;border-radius:10px;overflow:hidden}
header,.meta,.labels,.step{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
header{background:#f4f8f5;padding:11px 15px;justify-content:space-between;border-bottom:1px solid #dce7e1}
.meta{gap:6px 12px;color:#526963;font-size:13px;font-variant-numeric:tabular-nums}
strong{font-size:14px;color:#14614f;display:flex;align-items:center;gap:8px}
strong::before{content:'';width:7px;height:7px;border-radius:50%;background:#219677}
code,pre{font:13px/1.55 ui-monospace,Consolas,monospace}
code{color:#33596e}
button{color:#14614f;background:white;border:1px solid #c5d5cd;border-radius:7px;padding:5px 10px;cursor:pointer;font:600 13px/1.5 system-ui,sans-serif}
button:hover,button[aria-pressed=true]{background:#e5f4ed;border-color:#76a992}
section,pre{max-height:62vh;overflow:auto;background:white;padding:16px}
pre{margin:0;white-space:pre-wrap;background:#f8faf9}
pre.text{max-height:none;margin:8px 0}
h2,h3,p{margin:0}
h2{font-size:19px}h3{font-size:14px;padding-bottom:8px;border-bottom:1px solid #dce7e1}
p{margin-top:8px}.url,small,footer,#empty{color:#526963}
small,.url,footer{font-size:13px}small{display:block;font-weight:400}
footer{padding-top:8px}
#empty{text-align:center;background:#f4f8f5;border:1px dashed #c5d5cd;border-radius:10px;padding:40px 18px}
.elements{margin-top:18px}
.element{display:grid;grid-template-columns:34px minmax(0,1fr) minmax(86px,16%) minmax(130px,28%);gap:8px;align-items:center;padding:11px 0}
.element+.element,.step+.step{border-top:1px solid #e3ebe5}
.element:last-child{padding-bottom:0}
.name,.step{font-weight:550}
.id{color:#647771}.labels{justify-content:flex-end;gap:5px}
.labels span{padding:3px 8px;border-radius:6px;color:#476275;background:#edf3f7;font-size:12px}
.labels .ready,.notice{background:#e4f5ea;color:#14614f}
.labels .blocked{background:#fff3dc;color:#815119}
.step{justify-content:space-between;margin-top:8px;padding:8px 0}
.step+.elements{margin-top:4px}
#dexter{margin-bottom:10px}
.error,.notice{padding:10px;border-radius:6px;margin:6px 0}
.error{background:#fff2ef;color:#902f22}
img{display:block;width:auto;max-width:100%;max-height:calc(62vh - 34px);margin:auto}
img.full-size{max-width:none;max-height:none}
@container(max-width:580px){
    section,pre,header{padding:10px}
    .element{grid-template-columns:24px minmax(0,1fr);gap:4px 8px}
    .element code:not(.id),.labels{grid-column:2;justify-content:start}
}
</style>
<button id="dexter" type="button" aria-pressed="false" hidden>Показать кадр Dexter</button>
<div id="empty" role="status"></div>
<article hidden>
    <header>
        <div class="meta"><strong>Последний ответ</strong><code></code><time></time><span></span></div>
        <button type="button" aria-pressed="false">Исходный JSON</button>
    </header>
    <section></section>
    <pre hidden></pre>
</article>
<footer>Обновляется после запросов к Tabrin. Скриншот появится, только если его запросили.</footer>`;

class AgentView extends HTMLElement {
    constructor() {
        super();
        this.attachShadow({mode:'open'}).append(template.content.cloneNode(true));
        this.empty = this.shadowRoot.querySelector('#empty');
        this.article = this.shadowRoot.querySelector('article');
        this.content = this.shadowRoot.querySelector('section');
        this.json = this.shadowRoot.querySelector('article > pre');
        this.toggle = this.shadowRoot.querySelector('article button');
        this.dexter = this.shadowRoot.querySelector('#dexter');
        this.dexter.onclick = () => {
            this.showDexter = !this.showDexter;
            this.restart();
        };
        this.toggle.onclick = () => {
            const image = this.content.querySelector('img');
            if (!image) return this.setRaw(this.json.hidden);
            const fullSize = image.classList.toggle('full-size');
            this.toggle.setAttribute('aria-pressed', String(fullSize));
            this.toggle.textContent = fullSize ? 'Вписать в окно' : 'Размер 1:1';
        };
        this.onVisibility = () => { if (this.scope) this.restart(); };
        this.after = '';
    }

    connectedCallback() {
        document.addEventListener('visibilitychange', this.onVisibility);
    }

    disconnectedCallback() {
        document.removeEventListener('visibilitychange', this.onVisibility);
        this.setSource(null);
    }

    setSource(scope, suffix = '', token = '') {
        if (scope === this.scope && suffix === this.suffix && token === this.token) return;
        this.showDexter = false;
        this.scope = scope;
        this.suffix = suffix;
        this.token = token;
        this.restart();
    }

    restart() {
        clearTimeout(this.timer);
        this.controller?.abort();
        this.dexter.hidden = this.scope !== 'desktop' || !this.token;
        this.dexter.textContent = this.showDexter ? 'Вернуться к ответу агента' : 'Показать кадр Dexter';
        this.dexter.setAttribute('aria-pressed', String(!!this.showDexter));
        this.shadowRoot.querySelector('footer').textContent = this.showDexter
            ? 'Последний JPEG для локальной модели. Этот кадр не включается в ответ агенту.'
            : 'Обновляется после запросов к Tabrin. Скриншот появится, только если его запросили.';
        this.clear(this.showDexter ? 'Dexter ещё не получал кадр.' : 'Пока нет ответов. Здесь появятся данные после первого запроса агента.');
        if (!this.scope || document.hidden) return;
        if (this.scope === 'desktop' && !this.token) {
            this.clear('Для просмотра подключите окно Windows в этой вкладке.');
            return;
        }
        this.controller = new AbortController();
        this.poll(this.controller.signal);
    }

    clear(message) {
        this.after = '';
        if (this.imageURL) URL.revokeObjectURL(this.imageURL);
        this.imageURL = null;
        this.content.replaceChildren();
        this.json.textContent = '';
        this.empty.textContent = message;
        this.empty.hidden = false;
        this.article.hidden = true;
    }

    setRaw(raw) {
        this.content.hidden = raw;
        this.json.hidden = !raw;
        this.toggle.setAttribute('aria-pressed', String(raw));
        this.toggle.textContent = raw ? 'К обзору' : 'Исходный JSON';
    }

    display(headers, result, local = false) {
        const image = result instanceof Blob;
        const raw = !image && !this.json.hidden;
        this.clear('');
        const value = name => headers.get('X-Reply-' + name);
        const stamp = new Date(Number(value('Time')));
        this.article.querySelector('strong').textContent = local ? 'Локальный снимок' : this.showDexter ? 'Вход модели' : 'Последний ответ';
        this.article.querySelector('code').textContent = local || value('Path');
        this.article.querySelector('time').textContent = stamp.toLocaleTimeString('ru');
        const kind = image ? result.type.split('/')[1].toUpperCase() : 'JSON';
        this.article.querySelector('.meta span').textContent = [kind, 'HTTP ' + value('Status'), value('Ms') + ' мс'].join(' · ');
        this.setRaw(raw);
        if (image) {
            this.toggle.textContent = 'Размер 1:1';
            const img = node('img');
            img.alt = local ? 'Локальный снимок всего монитора' : this.showDexter ? 'Входной кадр Dexter' : 'Снимок, отправленный агенту';
            this.imageURL = URL.createObjectURL(result);
            img.src = this.imageURL;
            this.content.append(img);
        } else {
            this.content.append(summary(result));
            this.json.textContent = JSON.stringify(result, null, 2);
        }
        this.empty.hidden = true;
        this.article.hidden = false;
        this.after = value('Id');
    }

    async poll(signal) {
        try {
            const headers = {'Content-Type':'application/json','X-Tabrin-Panel':'desktop'};
            if (this.token) headers.Authorization = 'Bearer ' + this.token;
            const response = await fetch('/api/desktop/feed' + this.suffix, {
                method:'POST', headers, cache:'no-store',
                body:JSON.stringify({scope:this.showDexter ? 'dexter' : this.scope, after:this.after}),
                signal:AbortSignal.any([signal, AbortSignal.timeout(5000)])
            });
            if (signal.aborted) return;
            if (response.status === 204) {
                if (!response.headers.has('X-Reply-Id')) this.clear(this.showDexter ? 'Dexter ещё не получал кадр.' : 'Пока нет ответов. Здесь появятся данные после первого запроса агента.');
                return;
            }
            if (!response.ok) {
                const errors = {403:'Доступ к Windows остановлен.',404:'Сессия закрыта.',409:'Включено ручное управление.',413:'Ответ слишком большой для превью.'};
                this.clear(errors[response.status] || 'Ответ недоступен.');
                return;
            }
            const image = response.headers.get('Content-Type').startsWith('image/');
            const result = image ? await response.blob() : await response.json();
            if (!signal.aborted) this.display(response.headers, result);
        } catch {
            if (!signal.aborted) this.clear('Не удалось получить ответ. Восстанавливаю связь с Tabrin…');
        } finally {
            if (!signal.aborted) this.timer = setTimeout(() => this.poll(signal), 350);
        }
    }
}

customElements.define('agent-view', AgentView);

const monitorTemplate = document.createElement('template');
monitorTemplate.innerHTML = `
<style>
:host{display:block;color:#172e2b;font:14px/1.5 system-ui,sans-serif}
:host([hidden]),[hidden]{display:none!important}
*{box-sizing:border-box}
.controls{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
select,button,input{font:inherit;padding:7px 10px;color:#14614f;background:#fff;border:1px solid #c5d5cd;border-radius:8px;cursor:pointer;max-width:100%}
form{background:#f4f8f5;border:1px solid #dce7e1;border-radius:10px;padding:10px 12px;margin:12px 0}
form label{display:flex;align-items:center;gap:6px}
input{width:72px;cursor:text;color:#172e2b}
output{color:#14614f;font-variant-numeric:tabular-nums}
select{color:#172e2b}button{font-weight:600}button:hover{background:#edf5ee}
button:disabled,select:disabled{opacity:.55;cursor:default}
#capture{background:#14614f;color:white;border-color:#14614f}
#stop{color:#922f29;border-color:#e9bebd}
#status{color:#14614f;font-variant-numeric:tabular-nums}
p{margin:9px 0 12px;color:#526963;font-size:13px}
#notice{color:#14614f}#notice.error{color:#922f29}
</style>
<div class="controls">
    <select aria-label="Монитор" id="displays"></select>
    <button id="capture" type="button">Снять кадр</button>
    <button id="allow" type="button">Разрешить агенту на 10 минут</button>
    <button id="copy" type="button" hidden>Скопировать подключение</button>
    <button id="stop" type="button" hidden>Остановить</button>
    <span id="status"></span>
</div>
<p id="info"></p>
<form class="controls" id="series">
    <strong>Локальное превью</strong>
    <label>Лимит, кадр/с <input type="number" id="fps" min="1" max="60" value="5" required></label>
    <label>Всего кадров <input type="number" id="frames" min="2" max="120" value="10" required></label>
    <button id="startSeries" type="submit">Начать серию</button>
    <button id="cancelSeries" type="button" hidden>Остановить серию</button>
    <output id="progress"></output>
</form>
<p id="notice" role="status" hidden></p>
<agent-view></agent-view>`;

class MonitorView extends HTMLElement {
    constructor() {
        super();
        this.attachShadow({mode:'open'}).append(monitorTemplate.content.cloneNode(true));
        this.viewer = this.shadowRoot.querySelector('agent-view');
        this.select = this.get('displays');
        this.select.onchange = () => this.resetFrame();
        this.token = '';
        this.active = false;
        this.busy = false;
        for (const id of ['fps', 'frames']) {
            const input = this.get(id);
            const key = 'tabrin.monitor.' + id;
            try {
                input.value = localStorage.getItem(key) ?? input.defaultValue;
                if (!input.validity.valid) input.value = input.defaultValue;
            } catch {}
            input.onchange = () => {
                if (!input.validity.valid) return;
                this.get('progress').textContent = '';
                try { localStorage.setItem(key, input.value); } catch {}
            };
        }
        this.get('series').onsubmit = event => {
            event.preventDefault();
            this.run(() => this.previewSeries());
        };
        this.get('cancelSeries').onclick = () => this.series?.abort();
        this.onHide = () => { if (document.hidden) this.series?.abort(); };
        this.onEscape = event => { if (event.key === 'Escape') this.series?.abort(); };
        this.get('capture').onclick = () => this.run(() => this.capture());
        this.get('allow').onclick = () => this.run(async () => {
            const result = await this.request('connect', {monitor:this.select.value});
            this.token = result.token;
            this.identity = result.window.monitor;
            this.render({window:result.window, seconds:600});
            await this.capture();
        });
        this.get('stop').onclick = async () => {
            this.get('stop').disabled = true;
            try {
                await this.request('stop');
                this.render({window:null});
                this.message('Доступ остановлен');
            } catch (error) { this.message(error.message, true); }
            finally { this.get('stop').disabled = false; }
        };
        this.get('copy').onclick = () => this.run(async () => {
            const base = location.origin;
            await navigator.clipboard.writeText([
                'Tabrin · ' + this.select.selectedOptions[0].textContent,
                'Authorization: Bearer ' + this.token,
                'GET ' + base + '/api/desktop/screenshot',
                'POST ' + base + '/api/quick · Content-Type: application/json',
                '{"scope":"desktop","steps":[{"action":"windows"}]}',
                'focus с hwnd выбирает окно. observe читает активное окно. click с point [x,y] без селектора использует пиксели от левого верхнего угла монитора. Селектор задаёт точные name, role или test_id.',
                'Схема ' + base + '/docs'
            ].join('\n'));
            this.message('Подключение с временным ключом скопировано');
        });
    }

    get(id) { return this.shadowRoot.getElementById(id); }

    connectedCallback() {
        document.addEventListener('visibilitychange', this.onHide);
        document.addEventListener('keydown', this.onEscape);
    }

    disconnectedCallback() {
        document.removeEventListener('visibilitychange', this.onHide);
        document.removeEventListener('keydown', this.onEscape);
        this.setActive(false);
    }

    message(text, error = false) {
        const field = this.get('notice');
        field.hidden = !text;
        field.textContent = text;
        field.classList.toggle('error', error);
    }

    async request(path, data = {}, signal) {
        const timeout = AbortSignal.timeout(8000);
        const response = await fetch('/api/desktop/' + path, {
            method:'POST', cache:'no-store', headers:{'Content-Type':'application/json','X-Tabrin-Panel':'desktop'},
            body:JSON.stringify(data), signal:signal ? AbortSignal.any([signal, timeout]) : timeout
        });
        if (!response.ok) {
            const error = await response.json();
            throw Error(typeof error.detail === 'string' ? error.detail : 'Запрос отклонён');
        }
        return path === 'monitor-preview' ? response.blob() : response.json();
    }

    async run(fn) {
        if (this.busy) return;
        this.busy = true;
        this.message('');
        this.updateButtons();
        try { await fn(); }
        catch (error) { this.message(error.message, true); }
        finally { this.busy = false; this.updateButtons(); }
    }

    updateButtons() {
        this.select.disabled = this.busy || !!this.token;
        this.get('allow').disabled = this.get('capture').disabled = this.busy || !this.select.value;
        this.get('copy').disabled = this.busy;
        this.get('startSeries').disabled = this.busy || !this.select.value;
        this.get('fps').disabled = this.get('frames').disabled = this.busy;
    }

    resetFrame() {
        this.get('progress').textContent = '';
        this.viewer.clear('Нажмите «Снять кадр», чтобы увидеть весь монитор вместе с панелью задач.');
        this.get('capture').textContent = 'Снять кадр';
    }

    async previewSeries() {
        if (this.token || !this.active || document.hidden) return;
        const fps = this.get('fps').valueAsNumber;
        const limit = this.get('frames').valueAsNumber;
        const progress = this.get('progress');
        this.series = new AbortController();
        const {signal} = this.series;
        this.get('startSeries').hidden = true;
        this.get('cancelSeries').hidden = false;
        const start = performance.now();
        let count = 0;
        progress.textContent = 'Съёмка…';
        try {
            while (count < limit && !signal.aborted) {
                const tick = performance.now();
                await this.capture(signal);
                if (signal.aborted) break;
                count++;
                const rate = count > 1 ? ' · ' + ((count - 1) * 1000 / (tick - start)).toFixed(1) + ' кадр/с' : '';
                progress.textContent = count + ' из ' + limit + rate;
                const delay = Math.ceil(tick + 1000 / fps - performance.now());
                if (count < limit && delay > 0) await new Promise(resolve => setTimeout(resolve, delay));
            }
        } catch (error) {
            progress.textContent = '';
            if (!signal.aborted) throw error;
        } finally {
            if (signal.aborted && this.active) progress.textContent = 'Остановлено · ' + count + ' из ' + limit;
            this.series = null;
            this.get('startSeries').hidden = false;
            this.get('cancelSeries').hidden = true;
        }
    }

    async capture(signal) {
        if (this.token) {
            const token = this.token;
            if (this.viewer.showDexter) this.viewer.dexter.click();
            const response = await fetch('/api/desktop/screenshot', {
                headers:{Authorization:'Bearer ' + token},cache:'no-store',signal:AbortSignal.timeout(8000)
            });
            if (token !== this.token) return;
            if (!response.ok) throw Error((await response.json()).detail);
            await response.blob();
            return;
        }
        const start = performance.now();
        if (!signal) this.get('progress').textContent = '';
        const image = await this.request('monitor-preview', {monitor:this.select.value}, signal);
        if (!this.active || signal?.aborted) return;
        const headers = new Headers({
            'X-Reply-Time':String(Date.now()),'X-Reply-Status':'200',
            'X-Reply-Ms':(performance.now() - start).toFixed(1)
        });
        this.viewer.display(headers, image, this.select.selectedOptions[0].textContent);
        this.get('capture').textContent = 'Обновить кадр';
    }

    render(data) {
        const current = data.window;
        if (this.token && (!current || current.monitor !== this.identity)) {
            this.token = '';
            this.viewer.setSource(null);
            this.resetFrame();
        }
        const connected = !!this.token;
        this.get('series').hidden = !!current;
        this.get('allow').hidden = !!current;
        this.get('stop').hidden = !current;
        this.get('copy').hidden = !connected;
        this.get('status').textContent = current
            ? (current.monitor ? current.app : 'Окно Windows') + ' · ' + Math.floor(data.seconds/60) + ':' + String(data.seconds%60).padStart(2,'0')
            : 'Доступ выключен';
        this.get('info').textContent = connected
            ? 'Агент может видеть весь монитор и управлять приложениями. Esc останавливает доступ. Закрытие вкладки его не отзывает.'
            : current ? 'Уже есть подключение к Windows. Для смены доступа остановите его. Разовый кадр остаётся в этой вкладке.'
            : 'Снимки и серия видны только здесь. Вкладка хранит последний кадр. С разрешением агент сможет видеть весь монитор и управлять приложениями.';
        this.viewer.shadowRoot.querySelector('footer').hidden = !connected;
        if (connected) {
            this.select.value = this.identity;
            this.get('capture').textContent = 'Обновить кадр';
            if (this.active) this.viewer.setSource('desktop','',this.token);
        }
        this.updateButtons();
    }

    setActive(active) {
        if (active === this.active) return;
        this.series?.abort();
        this.active = active;
        clearInterval(this.timer);
        this.viewer.setSource(null);
        this.resetFrame();
        this.message('');
        if (!active) return;
        this.run(async () => {
            const previous = this.select.value;
            const displays = await this.request('monitors');
            const options = displays.map(m => new Option(
                'Монитор ' + m.number + ' · ' + m.width + ' × ' + m.height + (m.primary ? ' · основной' : ''), m.monitor
            ));
            this.select.replaceChildren(...options);
            if (displays.some(m => m.monitor === previous)) this.select.value = previous;
            this.render(await this.request('status'));
        });
        this.timer = setInterval(async () => {
            if (this.busy || document.hidden || this.refreshing) return;
            this.refreshing = true;
            const token = this.token;
            try {
                const state = await this.request('status');
                if (this.active && !this.busy && !this.get('stop').disabled && token === this.token) this.render(state);
            } catch { this.message('Нет связи с Tabrin', true); }
            finally { this.refreshing = false; }
        }, 1000);
    }
}

customElements.define('monitor-view', MonitorView);
