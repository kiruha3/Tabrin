'use strict';
const $ = id => document.getElementById(id);
const movingGoal = count => 'Нажми движущиеся зелёные кнопки от 1 до '+count+' по порядку, каждую один раз';
const examples = {
    auto:'Покажи окно ',
    moving:movingGoal($('target_count').value),
    buttons:'Нажми четыре кнопки в порядке возрастания',
    canvas:'Нажми зелёные кнопки 1, 2, 3 и 4 по порядку',
    stream:'Нажми START после перемещения кнопки',
    browser:'Открой браузер',
    slider:'Drag the green slider handle horizontally to the orange target and release it',
    path:'Drag the green dot along the path to the orange circle'
};
let running = false, loading = false, recognition, version = 0, continuation, approvalToken, discarding, lastFocus;
let runVersion = 0, stopRequested = false, stopping;
const placeholder = $('goal').placeholder;
function followUp(data) {
    continuation = data?.reply_to;
    approvalToken = data?.ok ? data.review?.token : undefined;
    lastFocus = data?.ok && data.scene === 'focus' && data.selected_app
        ? {app:data.selected_app, until:Date.now()+600000} : null;
    $('newTask').hidden = !continuation && !approvalToken && !lastFocus;
    $('goal').placeholder = continuation ? 'Ответьте на уточнение · '+data.selected_app
        : lastFocus ? 'Что сделать в '+lastFocus.app+'?' : placeholder;
    document.querySelectorAll('#examples [data-scene]').forEach(button => button.hidden = !!continuation);
}
$('newTask').onclick = () => { clearTask(); $('goal').focus(); };
const benchSurfaces = {canvas:'windows',moving:'windows'};
const pointerChoices = {moving:'gesture',other:'gesture'};
const hasBenchSurface = scene => Object.hasOwn(benchSurfaces, scene);
const pointerGroup = scene => scene === 'moving' ? 'moving' : 'other';
const supportsPlanning = (scene, engine) => engine === 'direct' && ['auto','window','canvas','moving','buttons'].includes(scene);
const supportsVisualRate = (scene, engine) => engine === 'direct' && ['auto','window'].includes(scene);
const isGestureBench = scene => scene === 'slider' || scene === 'path';
const supportsPointer = (scene, engine, surface) => engine === 'direct'
    && (['auto','window','buttons'].includes(scene) || (hasBenchSurface(scene) && surface === 'windows'));
const pointerLabels = {gesture:'Жесты Dexter',locate:'Одиночный клик'};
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
function canSend(goal) {
    const scene = $('scene').value;
    return !running && !!goal.trim() && (isGestureBench(scene) || (!loading && !!$('model').value))
        && (scene !== 'window' || !!$('hwnd').value);
}
function update() {
    const scene = $('scene').value;
    const bench = isGestureBench(scene);
    const engine = $('engine').value;
    const direct = engine === 'direct';
    const pointerAvailable = supportsPointer(scene, engine, $('surface').value);
    const showEngine = !['browser','stream'].includes(scene) && !bench;
    $('activeMode').textContent = [
        $('scene').selectedOptions[0].textContent,
        bench ? '' : $('model').value,
        showEngine ? $('engine').selectedOptions[0].textContent : '',
        bench ? pointerLabels.gesture : pointerAvailable ? pointerLabels[$('pointer').value] : ''
    ].filter(Boolean).join(' · ');
    $('send').disabled = !canSend($('goal').value);
    $('send').hidden = running;
    $('stop').hidden = !running;
    for (const control of document.querySelectorAll('#settings select, #settings button, #examples button, #goal')) control.disabled = running;
    $('voice').disabled = running && $('voiceMode').value !== 'command';
    $('engine').disabled = running || !showEngine || hasBenchSurface(scene);
    $('mode').disabled = running || direct || ['browser','stream'].includes(scene);
    if (direct) $('mode').value = 'batch';
    const planningAvailable = supportsPlanning(scene, engine);
    $('planning').disabled = running || !planningAvailable;
    $('planning').parentElement.hidden = !planningAvailable;
    const visualRateAvailable = supportsVisualRate(scene, engine);
    $('stream_fps').disabled = running || !visualRateAvailable;
    $('stream_fps').parentElement.hidden = !visualRateAvailable;
    $('win').hidden = scene !== 'window';
    $('canvasSource').hidden = !hasBenchSurface(scene);
    $('target_count').parentElement.hidden = scene !== 'moving';
    $('target_count').disabled = running || scene !== 'moving';
    $('engine').parentElement.hidden = !showEngine;
    $('mode').parentElement.hidden = direct || !showEngine;
    $('pointer').disabled = running || !pointerAvailable;
    $('pointer').parentElement.hidden = !pointerAvailable;
    $('pointerHelp').textContent = visualRateAvailable
        ? 'Жесты используют выбранную частоту. При одиночном кадре — 10 кадров/с.'
        : 'Жесты используют 10 кадров/с.';
    $('modelSettings').hidden = bench;
    $('scope').textContent = visualRateAvailable
        ? 'Dexter наводится по свежим кадрам. Поиск и выбор результата обрабатываются локально.'
        : {
        canvas:'Цифры нарисованы на холсте. Dexter видит только кадр, стенд независимо считает попадания.',
        moving:'Маленькие круглые кнопки движутся по всему полю со случайными траекториями. В браузере доступен одиночный клик.',
        buttons:'Стенд откроется в отдельном окне. Успех подтверждает сама страница.',
        stream:'Dexter получает поток кадров локально. Кнопка START сменит положение через 450 мс.',
        auto:'Модель выберет приложение и будет проверять доступные элементы после действий. При нескольких окнах можно закрепить нужное.',
        window:'Только выбранное окно. Агент видит названия элементов и может нажимать их, заполнять пустые поля и прокручивать окно.',
        browser:'Откроется отдельное окно Chromium с пустой вкладкой.',
        slider:'Dexter перетаскивает ручку ползунка в окне Windows. Частота кадров — 10 кадров/с.',
        path:'Dexter ведёт маркер по дорожке в окне Windows. Частота кадров — 10 кадров/с.'
    }[scene];
    $('dataScope').textContent = bench
        ? 'Команда и кадры передаются локальному Dexter. Стенд работает без планировщика.'
        : $('provider').value === 'ollama' ? 'Ollama планирует локально.'
        : planningAvailable
            ? 'DreamAgent получает команду и имена приложений для планирования. Кадры остаются на ПК.'
            : 'DreamAgent получает команду, имена приложений и подписи элементов окна. Снимки остаются на ПК.';
}
async function windows() {
    $('hwnd').replaceChildren(new Option('Выберите окно',''));
    update();
    try {
        const list = await post('desktop/windows');
        for (const item of list) $('hwnd').add(new Option(item.app+' · '+item.title, item.hwnd));
    } catch (e) { $('notice').textContent = e.message; }
}
function clearTask(usedToken) {
    closeVoice();
    const token = continuation || approvalToken;
    followUp();
    document.querySelectorAll('.approval').forEach(el => el.remove());
    if (token && token !== usedToken) {
        $('discardNotice').textContent = '';
        discarding = post('skydrive/discard',{token}).catch(() => {
            $('discardNotice').textContent = 'Сервер не подтвердил отзыв разрешения.';
        }).finally(() => { discarding = undefined; });
    }
}
function selectScene() {
    clearTask();
    const scene = $('scene').value;
    if (scene === 'stream') $('engine').value = 'dexter';
    if (scene === 'browser') $('engine').value = 'uia';
    const bench = isGestureBench(scene);
    if (hasBenchSurface(scene) || bench) $('engine').value = 'direct';
    if (hasBenchSurface(scene)) $('surface').value = benchSurfaces[scene];
    $('pointer').value = pointerChoices[pointerGroup(scene)];
    if (bench) {
        $('notice').textContent = '';
        state('Готов');
    }
    if (['window','auto','buttons'].includes(scene)) $('engine').value = localStorage.getItem('sky.engine') || 'direct';
    if (scene === 'window') windows();
    if (['stream','browser'].includes(scene)) $('mode').value = 'batch';
    if (bench || scene === 'moving' || !$('goal').value || Object.values(examples).includes($('goal').value)) $('goal').value = examples[scene] || '';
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
        if (!isGestureBench($('scene').value)) {
            state('Готов');
            $('notice').textContent = '';
        }
    } catch (e) {
        if (seq !== version || isGestureBench($('scene').value)) return;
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
function showMovingSummary(data, reply, attempts, order, targetCount) {
    const first = attempts[0];
    const firstKnown = Number.isInteger(first?.expected);
    let firstResult = 'результат неизвестен';
    if (first?.button === null) firstResult = 'промах';
    if (firstKnown && Number.isInteger(first.button)) {
        firstResult = first.button === first.expected ? 'попадание' : 'промах, нажата '+first.button+' вместо '+first.expected;
    }
    const firstMs = data.steps[0]?.ms;
    const firstTime = Number.isFinite(firstMs) ? Math.round(firstMs)+' мс' : 'время неизвестно';
    reply.append(element('p','Первая цель · '+firstTime+' · '+firstResult));

    const restHits = firstKnown && order ? order.filter(button => button !== first.expected).length : '—';
    const restCount = Number.isInteger(targetCount) ? targetCount-1 : '—';
    const times = data.steps.slice(1).map(step => step.ms).filter(Number.isFinite);
    const average = times.length ? Math.round(times.reduce((sum, ms) => sum + ms,0)/times.length)+' мс' : '—';
    const action = data.pointer === 'gesture' ? 'жеста' : 'клика';
    reply.append(element('p','Остальные цели · '+restHits+'/'+restCount+' · среднее время '+action+' '+average));
}
function show(data, reply, interrupted = false) {
    const moving = data.scene === 'moving';
    const movingComplete = moving && data.completed === true;
    const field = data.field;
    const order = Array.isArray(field?.order) ? field.order : null;
    const attempts = Array.isArray(field?.attempts) ? field.attempts : [];
    const targetCount = field?.target_count;
    const score = (order?.length ?? '—')+' из '+(targetCount ?? '—');
    const completedTitle = 'Серия завершена · '+score;
    const spent = data.steps.reduce((sum, step) => sum + (Number.isFinite(step.ms) ? step.ms : 0),0);
    $('total').textContent = seconds(data.total_ms);
    $('think').textContent = seconds(data.llm_ms);
    $('calls').textContent = data.calls.length;
    $('tokens').textContent = data.tokens ?? '—';
    $('taskMetrics').hidden = !(data.attempt > 1);
    $('task_ms').textContent = Number.isFinite(data.task_ms) ? seconds(data.task_ms) : '—';
    $('user_wait_ms').textContent = Number.isFinite(data.user_wait_ms) ? seconds(data.user_wait_ms) : '—';
    $('task_calls').textContent = data.task_calls ?? '—';
    $('task_tokens').textContent = data.task_tokens ?? '—';
    const milestoneIds = ['first_action_ms','first_token_ms','first_step_ms'];
    for (const id of milestoneIds) {
        const metric = $(id);
        const ms = data[id];
        metric.parentElement.hidden = !Number.isFinite(ms);
        metric.textContent = Number.isFinite(ms) ? Math.round(ms)+' мс' : '';
    }
    const planning = data.planning === 'stream' ? 'потоковое' : data.planning === 'batch' ? 'пакетное' : '';
    const hasFallback = typeof data.stream_fallback === 'boolean';
    const details = [];
    if (planning) details.push('Планирование · '+planning);
    if (hasFallback) details.push('Переход на пакетное · '+(data.stream_fallback ? 'да' : 'нет'));
    $('planningResult').textContent = details.join(' · ');
    $('planningResult').hidden = !details.length;

    const mayOverlap = data.planning === 'stream' || data.stream_fallback === true
        || (!planning && (hasFallback || milestoneIds.some(id => Number.isFinite(data[id]))))
        || spent + data.llm_ms > data.total_ms;
    $('breakdown').hidden = mayOverlap;
    const timings = 'Модель '+seconds(data.llm_ms)+' · Действия '+seconds(spent);
    if (mayOverlap) {
        $('summary').textContent = timings;
    } else {
        const total = Math.max(1,data.total_ms);
        $('llm').style.width = 100*data.llm_ms/total+'%';
        $('input').style.width = 100*spent/total+'%';
        $('summary').textContent = timings+' · Остальное '+seconds(data.total_ms-spent-data.llm_ms);
    }
    const result = {
        point:data.pointer === 'gesture' ? 'Действия мышью выполнены · результат не подтверждён' : 'Клики выполнены · результат не подтверждён',
        moving:'Движущиеся кнопки · серия пройдена',canvas:'Canvas · серия пройдена',agent:'Агент завершил работу',review:'Подтвердите действие',
        focus:'Окно активировано',buttons:'Серия пройдена',stream:'Цель нажата',browser:'Браузер открыт',
        slider:'Ползунок · цель достигнута',path:'Дорожка · цель достигнута'
    };
    const title = interrupted ? 'Продолжение отменено' : movingComplete ? completedTitle : data.ok ? result[data.scene]
        : data.clarify ? 'Нужно уточнение' : data.error || (moving ? 'Серия не пройдена' : '');
    reply.replaceChildren(element('strong',title,data.ok || data.clarify || movingComplete ? '' : 'error'));
    if (data.clarify) {
        reply.append(element('p',data.error));
        if (!interrupted && data.choices?.length) {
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
        const gesture = step.action === 'gesture' || step.source === 'dexter_gesture';
        const label = gesture ? ['Жест',step.label].filter(Boolean).join(' · ')
            : {reuse:'Поиск уже заполнен',launch:'Chromium',focus:'Окно · '+step.label,fill:'Ввод · '+step.label,click:'Нажатие · '+step.label,scroll:'Прокрутка'}[step.action];
        const row = element('div',label || 'Кнопка «'+step.label+'»',gesture ? 'entry gesture' : 'entry');
        const details = [];
        if (step.source === 'dexter' || step.source === 'dexter_gesture') {
            const source = gesture ? 'Жесты Dexter' : 'Dexter';
            details.push(Number.isFinite(step.prediction_ms) ? source+' '+Math.round(step.prediction_ms)+' мс' : source);
        }
        if (step.source === 'uia_fallback') details.push('UIA');
        if (Number.isFinite(step.presses)) details.push('Нажатия '+step.presses);
        if (Number.isFinite(step.scroll_ticks)) details.push('Шаги прокрутки '+step.scroll_ticks);
        if (gesture && step.verified === false) details.push(movingComplete ? 'Промах' : 'Без подтверждения');
        if (Number.isFinite(step.ms)) details.push((step.verified ? '✓ ' : '')+Math.round(step.ms)+' мс');
        else if (step.verified) details.push('✓');
        row.append(element('span',details.join(' · ')));
        reply.append(row);
    }
    const parts = [];
    if (!isGestureBench(data.scene) && data.model) parts.push(data.model);
    if (data.scene !== 'browser') {
        const engine = {direct:'Dexter напрямую',dexter:'Dexter + UIA',uia:'Windows UIA'}[data.engine];
        if (engine) parts.push(engine);
    }
    if (pointerLabels[data.pointer]) parts.push(pointerLabels[data.pointer]);
    if (data.lookup_ms != null) parts.push('Локальный поиск '+Math.round(data.lookup_ms)+' мс');
    if (data.surface) parts.push(data.surface === 'windows' ? 'Мышь Windows' : 'Вкладка стенда');
    if (Number.isInteger(targetCount)) parts.push('Попадания '+score);
    if (order) parts.push('Порядок попаданий '+(order.join(' → ') || '—'));
    if (Number.isFinite(field?.misses)) parts.push('Промахи '+field.misses);
    if (Number.isFinite(field?.diameter_px)) parts.push('Диаметр '+field.diameter_px.toLocaleString('ru-RU')+' px');
    if (data.input_sent && !movingComplete) parts.push('Ввод уже отправлен. Не повторяйте');
    reply.append(element('small',parts.join(' · ')));
    if (movingComplete) showMovingSummary(data,reply,attempts,order,targetCount);
    if (moving || attempts.some(attempt => Number.isFinite(attempt?.distance_px))) {
        attempts.forEach((attempt,index) => {
            const details = ['Попытка '+(index+1)];
            if (Number.isFinite(attempt?.expected)) details.push('цель '+attempt.expected);
            if (Number.isFinite(attempt?.button)) details.push('нажата '+attempt.button);
            if (attempt?.button === null) details.push('мимо');
            if (Number.isFinite(attempt?.distance_px)) details.push('до центра цели '+attempt.distance_px.toLocaleString('ru-RU')+' px');
            reply.append(element('small',details.join(' · ')));
        });
    }
    if (movingComplete) state(completedTitle,data.ok ? 'series' : 'series ask');
    else if (data.verified === false && data.ok) state('Проверьте результат','ask');
    else state(data.ok ? 'Выполнено' : data.clarify ? 'Нужен выбор' : 'Остановлено',data.ok ? '' : data.clarify ? 'ask' : 'bad');
    if (!interrupted && data.ok && data.review) {
        const {target,label,text,action,token,replace} = data.review;
        state('Подтверждение','ask');
        const verb = replace ? 'Заменить черновик' : 'Заполнить';
        reply.append(element('strong',target),element('p',action === 'fill' ? verb+' «'+label+'» текстом «'+text+'»' : 'Нажать «'+label+'»'));
        if (data.review.draft) reply.append(element('p','Текст сообщения «'+data.review.draft+'»'));
        const actions = element('div','','controls approval');
        for (const approve of [true,false]) {
            const button = element('button',approve ? (action === 'fill' ? (replace ? 'Заменить черновик' : 'Ввести текст') : label) : 'Отменить',approve ? 'primary' : '');
            button.onclick = () => {
                if (!running && approvalToken === token) submit({token,approve});
            };
            actions.append(button);
        }
        reply.append(actions);
    }
    if (interrupted) state('Остановлено');
    $('chat').scrollTop = $('chat').scrollHeight;
}
async function stop() {
    closeVoice();
    if (!running) {
        if (continuation || approvalToken) {
            clearTask();
            state('Отменено');
        }
        return;
    }
    if (stopRequested) return;
    stopRequested = true;
    state('Остановка','busy');
    if (discarding || stopping) return;
    const versionToStop = runVersion;
    stopping = post('skydrive/stop').catch(() => {
        if (running && runVersion === versionToStop) stopRequested = false;
        $('notice').textContent = 'Сервер не подтвердил остановку. Нажмите Esc, чтобы повторить.';
    }).finally(() => { stopping = undefined; });
    await stopping;
}
$('compose').onsubmit = e => {
    e.preventDefault();
    return sendGoal($('goal').value.trim());
};
async function sendGoal(goal, clearGoal = true) {
    if (!canSend(goal)) return;
    if (continuation) {
        await submit({token:continuation,answer:goal}, undefined, clearGoal);
        return;
    }
    const scene = $('scene').value;
    if (isGestureBench(scene)) {
        await submit({scene,goal,engine:'direct',mode:'batch',planning:'batch',pointer:'gesture',surface:'windows'}, undefined, clearGoal);
        return;
    }
    const task = Object.fromEntries(['provider','model','scene','mode','engine'].map(id => [id,$(id).value.trim()]));
    task.goal = goal;
    if (supportsPlanning(task.scene, task.engine)) task.planning = $('planning').value;
    if (supportsVisualRate(task.scene, task.engine)) task.stream_fps = Number($('stream_fps').value);
    if (task.scene === 'window') task.hwnd = Number($('hwnd').value);
    if (hasBenchSurface(task.scene)) task.surface = $('surface').value;
    if (task.scene === 'moving') task.target_count = Number($('target_count').value);
    if (supportsPointer(task.scene, task.engine, task.surface)) task.pointer = $('pointer').value;
    if (task.scene === 'auto' && lastFocus && Date.now() < lastFocus.until) task.previous_app = lastFocus.app;
    await submit(task, undefined, clearGoal);
}
async function submit(task, display, clearGoal = true) {
    if (running) return;
    closeVoice();
    running = true;
    runVersion++;
    stopRequested = false;
    if (continuation || approvalToken || task.token) clearTask(task.token);
    update();
    state('В работе','busy');
    message(display || task.goal || task.answer || (task.approve ? 'Подтверждаю' : 'Отменить'),true);
    const reply = message('Подготовка задачи…');
    const start = performance.now();
    const timer = setInterval(()=>{reply.textContent='Выполняю команду · '+seconds(performance.now()-start)},250);
    try {
        if (discarding) await discarding;
        if (stopping) await stopping;
        const data = stopRequested ? {cancelled:true} : await post('skydrive/run',task);
        if (data.cancelled) {
            state('Отменено');
            reply.textContent='Действие отменено.';
            return;
        }
        followUp(data);
        const interrupted = stopRequested && !!(continuation || approvalToken);
        if (interrupted) clearTask();
        show(data, reply, interrupted);
        if (clearGoal && (data.ok || data.clarify)) $('goal').value = '';
    } catch (e) {
        state('Нет подтверждения','bad');
        reply.textContent = e.message+' · Проверьте окно перед повтором.';
    } finally {
        clearInterval(timer);
        running = false;
        update();
    }
}
function voiceState(listening, status = '') {
    $('voice').setAttribute('aria-pressed',String(listening));
    $('voice').setAttribute('aria-label',listening ? 'Выключить микрофон' : 'Включить микрофон');
    $('voice').title = listening ? 'Выключить микрофон' : 'Включить микрофон';
    $('voiceStatus').textContent = status;
    $('voicePreview').textContent = '';
    $('voiceEdit').hidden = true;
}
function closeVoice(status = '', ended = false) {
    const session = recognition;
    if (!session) return;
    recognition = undefined;
    voiceState(false,status);
    if (!ended) session.abort();
}
$('voice').onclick = () => {
    if (recognition) { closeVoice('Микрофон выключен.'); return; }
    const commandMode = $('voiceMode').value === 'command';
    const stopOnly = running;
    if (stopOnly && !commandMode) return;
    const Speech = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!Speech) {
        $('goal').focus();
        $('voiceStatus').textContent = 'Распознавание недоступно в этом браузере. Для диктовки Windows нажмите Win + H.';
        return;
    }
    if (!confirm('Браузер может передавать звук своей службе распознавания. Включить микрофон на одну фразу?')) return;
    const session = new Speech();
    recognition = session;
    session.lang = 'ru-RU';
    session.continuous = false;
    session.interimResults = commandMode;
    session.onresult = event => {
        if (recognition !== session) return;
        const results = Array.from(event.results);
        const text = results.map(result => result[0].transcript).join(' ').trim();
        if (!results.length || results.some(result => !result.isFinal)) {
            $('voicePreview').textContent = text;
            $('voiceEdit').hidden = !text || stopOnly || !!$('goal').value;
            return;
        }
        closeVoice('Микрофон выключен.');
        if (!text) return;
        if (commandMode && text.toLocaleLowerCase('ru-RU').replace(/^[\p{P}\s]+|[\p{P}\s]+$/gu,'') === 'стоп') {
            void stop();
        } else if (commandMode) {
            if (stopOnly || !canSend(text) || text.length > $('goal').maxLength) {
                $('voiceStatus').textContent = stopOnly ? 'Во время задачи доступна команда «стоп».'
                    : 'Голосовая команда не отправлена. Проверьте настройки и длину команды.';
                return;
            }
            void sendGoal(text, false);
        } else if (!running) {
            $('goal').value = text.slice(0,$('goal').maxLength);
            update();
        }
    };
    session.onerror = () => {
        if (recognition === session) closeVoice('Распознавание прервано. Проверьте доступ к микрофону или введите текст.');
    };
    session.onend = () => {
        if (recognition === session) closeVoice('Микрофон выключен.',true);
    };
    voiceState(true,stopOnly ? 'Микрофон включён. Скажите «стоп».' : 'Микрофон включён. Скажите одну фразу.');
    try { session.start(); } catch {
        closeVoice('Микрофон не запустился. Можно ввести команду текстом.',true);
    }
};
$('voiceEdit').onclick = () => {
    const text = $('voicePreview').textContent;
    if (!recognition || !text || $('goal').value) return;
    closeVoice('Микрофон выключен. Исправьте текст перед запуском.');
    $('goal').value = text.slice(0,$('goal').maxLength);
    $('goal').focus();
    update();
};
$('voiceMode').onchange = () => { closeVoice('Микрофон выключен.'); update(); };
function settingsChanged() {
    closeVoice('Микрофон выключен.');
    update();
}
for (const id of ['mode','planning','stream_fps']) $(id).onchange = settingsChanged;
$('target_count').onchange = () => {
    const previous = examples.moving;
    examples.moving = movingGoal($('target_count').value);
    if ($('scene').value === 'moving' && (!$('goal').value || $('goal').value === previous)) {
        $('goal').value = examples.moving;
    }
    settingsChanged();
};
$('surface').onchange = () => {
    const scene = $('scene').value;
    if (hasBenchSurface(scene)) benchSurfaces[scene] = $('surface').value;
    settingsChanged();
};
$('pointer').onchange = () => {
    pointerChoices[pointerGroup($('scene').value)] = $('pointer').value;
    settingsChanged();
};
window.addEventListener('pagehide',() => closeVoice());
$('goal').oninput = () => { closeVoice('Микрофон выключен.'); update(); };
$('goal').onkeydown = e => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); $('compose').requestSubmit(); }
};
document.addEventListener('keydown',e => { if (e.key === 'Escape' && !e.isComposing) stop(); });
$('stop').onclick = stop;
$('scene').onchange = selectScene;
$('engine').value = localStorage.getItem('sky.engine') || 'direct';
$('engine').onchange = () => { clearTask(); localStorage.setItem('sky.engine',$('engine').value); update(); };
$('hwnd').onchange = () => { clearTask(); update(); };
$('model').onchange = () => { clearTask(); localStorage.setItem('sky.model.'+$('provider').value,$('model').value); update(); };
$('provider').onchange = () => { clearTask(); refresh(); };
$('refresh').onclick = () => { clearTask(); refresh(); };
for (const button of document.querySelectorAll('[data-scene]')) button.onclick = () => {
    $('scene').value = button.dataset.scene === 'browser' ? 'auto' : button.dataset.scene;
    selectScene();
    $('goal').value = examples[button.dataset.scene];
    update();
    $('goal').focus();
};
refresh();
