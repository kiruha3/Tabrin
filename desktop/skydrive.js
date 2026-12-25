'use strict';
const $ = id => document.getElementById(id);
const examples = {
    auto:'Покажи окно ',
    buttons:'Нажми четыре кнопки в порядке возрастания',
    canvas:'Нажми зелёные кнопки 1, 2, 3 и 4 по порядку',
    stream:'Нажми START после перемещения кнопки',
    browser:'Открой браузер'
};
let running = false, loading = false, recognition, version = 0, continuation, lastFocus;
const placeholder = $('goal').placeholder;
function followUp(data) {
    continuation = data?.reply_to;
    lastFocus = data?.ok && data.scene === 'focus' && data.selected_app
        ? {app:data.selected_app, until:Date.now()+600000} : null;
    $('newTask').hidden = !continuation && !lastFocus;
    $('goal').placeholder = continuation ? 'Ответьте на уточнение · '+data.selected_app
        : lastFocus ? 'Что сделать в '+lastFocus.app+'?' : placeholder;
    document.querySelectorAll('#examples [data-scene]').forEach(button => button.hidden = !!continuation);
}
$('newTask').onclick = () => { clearTask(); $('goal').focus(); };
const seconds = ms => (ms/1000).toFixed(2).replace('.',',')+' с';
function state(text, kind='') {
    $('state').textContent = text;
    $('state').className = 'state '+kind;
}
async function post(path, body={}) {
    const response = await fetch('/api/'+path, {method:'POST',headers:{'Content-Type':'application/json','X-Tabrin-Panel':'desktop'},body:JSON.stringify(body)});
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Проверьте параметры задачи');
    return data;
}
function update() {
    const scene = $('scene').value;
    $('activeMode').textContent = [$('scene').selectedOptions[0].textContent,$('model').value, ['browser','stream'].includes(scene) ? '' : $('engine').selectedOptions[0].textContent].filter(Boolean).join(' · ');
    $('send').disabled = running || loading || !$('model').value || !$('goal').value.trim() || (scene === 'window' && !$('hwnd').value);
    $('send').hidden = running;
    $('stop').hidden = !running;
    for (const control of document.querySelectorAll('#settings select, #settings button, #examples button, #voice, #goal')) control.disabled = running;
    const direct = $('engine').value === 'direct';
    $('engine').disabled = running || ['browser','stream','canvas'].includes(scene);
    $('mode').disabled = running || direct || ['browser','stream'].includes(scene);
    if (direct) $('mode').value = 'batch';
    $('win').hidden = scene !== 'window';
    $('canvasSource').hidden = scene !== 'canvas';
    $('engine').parentElement.hidden = ['browser','stream'].includes(scene);
    $('mode').parentElement.hidden = direct || ['browser','stream'].includes(scene);
    $('scope').textContent = direct && ['auto','window'].includes(scene)
        ? 'Модель составляет план один раз. Dexter наводится по свежим кадрам. Поиск и выбор результата обрабатываются локально.'
        : {
        canvas:'Цифры нарисованы на холсте. Dexter видит только кадр, стенд независимо считает попадания.',
        buttons:'Стенд откроется в отдельном окне. Успех подтверждает сама страница.',
        stream:'Dexter получает поток кадров локально. Кнопка START сменит положение через 450 мс.',
        auto:'Модель выберет приложение и будет проверять доступные элементы после действий. При нескольких окнах можно закрепить нужное.',
        window:'Только выбранное окно. Агент видит названия элементов и может нажимать их, заполнять пустые поля и прокручивать окно.',
        browser:'Откроется отдельное окно Chromium с пустой вкладкой.'
    }[scene];
}
async function windows() {
    $('hwnd').replaceChildren(new Option('Выберите окно',''));
    update();
    try {
        const list = await post('desktop/windows');
        for (const item of list) $('hwnd').add(new Option(item.app+' · '+item.title, item.hwnd));
    } catch (e) { $('notice').textContent = e.message; }
}
function clearTask() {
    followUp();
    document.querySelectorAll('.approval').forEach(el => el.remove());
}
function selectScene() {
    clearTask();
    const scene = $('scene').value;
    if (scene === 'stream') $('engine').value = 'dexter';
    if (scene === 'browser') $('engine').value = 'uia';
    if (scene === 'canvas') $('engine').value = 'direct';
    if (['window','auto','buttons'].includes(scene)) $('engine').value = localStorage.getItem('sky.engine') || 'direct';
    if (scene === 'window') windows();
    if (['stream','browser'].includes(scene)) $('mode').value = 'batch';
    if (!$('goal').value || Object.values(examples).includes($('goal').value)) $('goal').value = examples[scene] || '';
    update();
}
async function refresh() {
    const seq = ++version;
    const provider = $('provider').value;
    loading = true;
    $('model').replaceChildren();
    state('Подключение','busy');
    update();
    if ($('scene').value === 'window') windows();
    try {
        const data = await post('skydrive/models?provider='+provider);
        if (seq !== version) return;
        for (const id of data.models) $('model').add(new Option(id,id));
        if (!data.models.length) throw new Error('Провайдер не вернул модели');
        const saved = localStorage.getItem('sky.model.'+provider);
        const wanted = data.models.includes(saved) ? saved : 'gpt-6-luna';
        if (data.models.includes(wanted)) $('model').value = wanted;
        state('Готов');
        $('notice').textContent = provider === 'dream' ? 'DreamAgent получает команду, имена приложений и подписи элементов окна. Снимки остаются на ПК.' : 'Планирование через локальную Ollama.';
    } catch (e) {
        if (seq !== version) return;
        state('Нет связи','bad');
        $('notice').textContent = e.message;
    } finally {
        if (seq === version) { loading = false; update(); }
    }
}
function element(tag, text, cls='') {
    const el = document.createElement(tag);
    el.className = cls;
    el.textContent = text;
    return el;
}
function message(text, me=false) {
    $('intro').hidden = true;
    const el = element('div',text,'bubble'+(me ? ' me' : ''));
    $('chat').append(el);
    while ($('chat').children.length > 21) $('chat').children[1].remove();
    $('chat').scrollTop = $('chat').scrollHeight;
    return el;
}
function show(data, reply) {
    const spent = data.steps.reduce((sum, step) => sum + step.ms,0);
    $('total').textContent = seconds(data.total_ms);
    $('think').textContent = seconds(data.llm_ms);
    $('calls').textContent = data.calls.length;
    $('tokens').textContent = data.tokens ?? '—';
    $('llm').style.width = 100*data.llm_ms/Math.max(1,data.total_ms)+'%';
    $('input').style.width = 100*spent/Math.max(1,data.total_ms)+'%';
    $('summary').textContent = 'Модель '+seconds(data.llm_ms)+' · Действия '+seconds(spent)+' · Остальное '+seconds(Math.max(0,data.total_ms-spent-data.llm_ms));
    const result = {point:'Клики выполнены · результат не подтверждён',canvas:'Canvas · серия пройдена',agent:'Агент завершил работу',review:'Подтвердите действие',focus:'Окно активировано',buttons:'Серия пройдена',stream:'Цель нажата',browser:'Браузер открыт'};
    reply.replaceChildren(element('strong',data.ok ? result[data.scene] : data.clarify ? 'Нужно уточнение' : data.error, data.ok || data.clarify ? '' : 'error'));
    if (data.clarify) {
        reply.append(element('p',data.error));
        if (data.choices?.length) {
            const choices = element('div','','controls approval');
            data.choices.forEach((choice,index) => {
                const button = element('button',choice.name+(choice.current ? ' · открыт' : ''));
                button.onclick = () => {
                    if (!running && continuation === data.reply_to)
                        submit({token:data.reply_to,answer:'#'+(index+1)},choice.name);
                };
                choices.append(button);
            });
            reply.append(choices);
        }
    }
    if (data.selected_app && !data.steps.some(step => step.action === 'focus')) {
        reply.append(element('p','Выбрано приложение · '+data.selected_app));
    }
    for (const step of data.steps) {
        const label = {reuse:'Поиск уже заполнен',launch:'Chromium',focus:'Окно · '+step.label,fill:'Ввод · '+step.label,click:'Нажатие · '+step.label,scroll:'Прокрутка'}[step.action];
        const row = element('div',label || 'Кнопка «'+step.label+'»','entry');
        const pointer = step.source === 'dexter' ? 'Dexter '+Math.round(step.prediction_ms)+' мс · ' : step.source === 'uia_fallback' ? 'UIA · ' : '';
        row.append(element('span',pointer+(step.verified ? '✓ ' : '')+Math.round(step.ms)+' мс'));
        reply.append(row);
    }
    const parts = [data.model, {direct:'Dexter напрямую',dexter:'Dexter + UIA',uia:'Windows UIA'}[data.engine]];
    if (data.lookup_ms != null) parts.push('Локальный поиск '+Math.round(data.lookup_ms)+' мс');
    if (data.scene === 'browser') parts.pop();
    if (data.surface) parts.push(data.surface === 'windows' ? 'Мышь Windows' : 'Вкладка стенда');
    if (data.field?.order) parts.push(data.field.order.join(' → '));
    if (data.field) parts.push('Промахи '+data.field.misses);
    if (data.input_sent) parts.push('Ввод уже отправлен. Не повторяйте');
    reply.append(element('small',parts.join(' · ')));
    state(data.ok ? 'Выполнено' : data.clarify ? 'Нужен выбор' : 'Остановлено',data.ok ? '' : data.clarify ? 'ask' : 'bad');
    if (data.verified === false && data.ok) state('Проверьте результат','ask');
    if (data.ok && data.review) {
        const {target,label,text,action,token,replace} = data.review;
        state('Подтверждение','ask');
        const verb = replace ? 'Заменить черновик' : 'Заполнить';
        reply.append(element('strong',target),element('p',action === 'fill' ? verb+' «'+label+'» текстом «'+text+'»' : 'Нажать «'+label+'»'));
        if (data.review.draft) reply.append(element('p','Текст сообщения «'+data.review.draft+'»'));
        const actions = element('div','','controls approval');
        for (const approve of [true,false]) {
            const button = element('button',approve ? (action === 'fill' ? (replace ? 'Заменить черновик' : 'Ввести текст') : label) : 'Отменить',approve ? 'primary' : '');
            button.onclick = () => {
                if (running) return;
                actions.remove();
                submit({token,approve});
            };
            actions.append(button);
        }
        reply.append(actions);
    }
    $('chat').scrollTop = $('chat').scrollHeight;
}
async function stop() {
    if (!running) return;
    state('Остановка','busy');
    try { await post('skydrive/stop'); } catch { $('notice').textContent = 'Нажмите Esc для остановки'; }
}
$('compose').onsubmit = async e => {
    e.preventDefault();
    if ($('send').disabled) return;
    if (recognition) recognition.abort();
    if (continuation) {
        const answer = $('goal').value.trim();
        await submit({token:continuation,answer});
        return;
    }
    const task = Object.fromEntries(['provider','model','scene','mode','engine','goal'].map(id => [id,$(id).value.trim()]));
    if (task.scene === 'window') task.hwnd = Number($('hwnd').value);
    if (task.scene === 'canvas') task.surface = $('surface').value;
    if (task.scene === 'auto' && lastFocus && Date.now() < lastFocus.until) task.previous_app = lastFocus.app;
    await submit(task);
};
async function submit(task, display) {
    document.querySelectorAll('.approval').forEach(el => el.remove());
    if (task.token) followUp();
    running = true;
    update();
    state('В работе','busy');
    message(display || task.goal || task.answer || (task.approve ? 'Подтверждаю' : 'Отменить'),true);
    const reply = message('Подготовка задачи…');
    const start = performance.now();
    const timer = setInterval(()=>{reply.textContent='Выполняю команду · '+seconds(performance.now()-start)},250);
    try {
        const data = await post('skydrive/run',task);
        if (data.cancelled) {
            state('Отменено');
            reply.textContent='Действие отменено.';
            return;
        }
        followUp(data);
        show(data, reply);
        if (data.ok || data.clarify) $('goal').value = '';
    } catch (e) {
        state('Нет подтверждения','bad');
        reply.textContent = e.message+' · Проверьте окно перед повтором.';
    } finally {
        clearInterval(timer);
        running = false;
        update();
    }
}
$('voice').onclick = () => {
    if (recognition) { recognition.stop(); return; }
    const Speech = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!Speech) {
        $('goal').focus();
        $('notice').textContent = 'В этом браузере диктовка недоступна. Для голосового ввода Windows нажмите Win + H.';
        return;
    }
    if (!confirm('Браузер может передать звук своей службе распознавания. Начать диктовку?')) return;
    recognition = new Speech();
    recognition.lang = 'ru-RU';
    recognition.onresult = e => { if (!running) { $('goal').value=e.results[0][0].transcript; $('goal').dispatchEvent(new Event('input')); } };
    recognition.onerror = () => { $('notice').textContent = 'Диктовка недоступна. Проверьте микрофон или нажмите Win + H.'; };
    recognition.onend = () => { recognition=null; $('voice').setAttribute('aria-pressed','false'); };
    $('voice').setAttribute('aria-pressed','true');
    recognition.start();
};
$('goal').oninput = update;
$('goal').onkeydown = e => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); $('compose').requestSubmit(); }
};
document.addEventListener('keydown',e => { if (e.key === 'Escape') stop(); });
$('stop').onclick = stop;
$('scene').onchange = selectScene;
$('engine').value = localStorage.getItem('sky.engine') || 'direct';
$('engine').onchange = () => { clearTask(); localStorage.setItem('sky.engine',$('engine').value); update(); };
$('hwnd').onchange = () => { clearTask(); update(); };
$('model').onchange = () => { clearTask(); localStorage.setItem('sky.model.'+$('provider').value,$('model').value); update(); };
$('provider').onchange = () => { clearTask(); refresh(); };
$('refresh').onclick = () => { clearTask(); refresh(); };
for (const button of document.querySelectorAll('[data-scene]')) button.onclick = () => {
    followUp();
    $('scene').value = button.dataset.scene === 'browser' ? 'auto' : button.dataset.scene;
    selectScene();
    $('goal').value = examples[button.dataset.scene];
    update();
    $('goal').focus();
};
refresh();
