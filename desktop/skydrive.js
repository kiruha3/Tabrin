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
    journey:'Покажи код для получения оплаченного заказа в пункте выдачи.',
    slider:'Drag the green slider handle horizontally to the orange target and release it',
    path:'Drag the green dot along the path to the orange circle'
};
let running = false, loading = false, recognition, version = 0, continuation, approvalToken, discarding, lastFocus;
let runVersion = 0, goalRevision = 0, voiceSequence = 0;
let taskMetricsContext, tokenRunVersion;
let stopRequested = false, runInvalidated = false, holdConsent, stopping, pendingRun, activeProgress, progressRequest;
let tabrinSpeechAvailable = false, speechProbe;
let previewContext = 0, previewConnection = 0;
let previewConnected = window.navigator?.onLine !== false;
const normalizePreviewFps = value => ['1','2','4','8'].includes(value) ? value : '4';
let continuationChoices = [], beforeJourneyGoal;
const nativeSpeech = () => window.SpeechRecognition || window.webkitSpeechRecognition;
const supportsNativeLocal = Speech => !!Speech?.prototype && 'processLocally' in Speech.prototype;
const supportsTabrinSpeech = () => typeof window.TabrinLocalSpeech === 'function';
function voiceProvider() {
    const Speech = nativeSpeech();
    if (!$('voiceLocal').checked) return Speech ? {Speech,kind:'browser'} : null;
    if (speechProbe) return null;
    if (tabrinSpeechAvailable && supportsTabrinSpeech()) return {Speech:window.TabrinLocalSpeech,kind:'tabrin'};
    return supportsNativeLocal(Speech) ? {Speech,kind:'native-local'} : null;
}
function cancelSpeechProbe() {
    const probe = speechProbe;
    speechProbe = undefined;
    probe?.controller?.abort();
}
async function checkLocalSpeech() {
    cancelSpeechProbe();
    tabrinSpeechAvailable = false;
    if (!$('voiceLocal').checked || !supportsTabrinSpeech()) return;
    const controller = typeof AbortController === 'function' ? new AbortController() : undefined;
    const probe = {controller};
    speechProbe = probe;
    try {
        const response = await fetch('/api/skydrive/speech',{
            method:'GET',headers:{'X-Tabrin-Panel':'desktop'},cache:'no-store',signal:controller?.signal
        });
        const available = response.ok && (await response.json()).available === true;
        if (speechProbe === probe) tabrinSpeechAvailable = available;
    } catch {} finally {
        if (speechProbe === probe) {
            speechProbe = undefined;
            update();
        }
    }
}
const placeholder = $('goal').placeholder;
function followUp(data) {
    continuation = data?.reply_to;
    continuationChoices = continuation && Array.isArray(data.choices) ? data.choices : [];
    approvalToken = data?.ok ? data.review?.token : undefined;
    tokenRunVersion = (continuation || approvalToken) ? runVersion : undefined;
    lastFocus = data?.ok && data.scene === 'focus' && data.selected_app
        ? {app:data.selected_app, until:Date.now()+600000} : null;
    $('newTask').hidden = !continuation && !approvalToken && !lastFocus;
    $('goal').placeholder = continuation ? 'Ответьте на уточнение · '+data.selected_app
        : lastFocus ? 'Что сделать в '+lastFocus.app+'?' : placeholder;
    document.querySelectorAll('#examples [data-scene]').forEach(button => button.hidden = !!continuation);
}
$('newTask').onclick = () => { clearTask(); update(); $('goal').focus(); };
const supportsConfirmation = scene => scene === 'auto' || scene === 'window';
function readSetting(key) {
    try { return localStorage.getItem(key); } catch { return null; }
}
function writeSetting(key, value) {
    try { localStorage.setItem(key,value); } catch {}
}
const benchSurfaces = {canvas:'windows',moving:'windows',journey:'windows'};
const pointerChoices = {};
const visualRates = {windows:'0',browser:'0'};
const hasBenchSurface = scene => Object.hasOwn(benchSurfaces, scene);
const hasTabPointer = scene => scene === 'canvas' || scene === 'moving';
const pointerGroup = (scene, surface) => hasTabPointer(scene) ? scene+'.'+surface : 'other';
const visualRateGroup = (scene, surface) => scene === 'moving' && surface === 'browser' ? 'browser' : 'windows';
function restoreSurfaceSettings() {
    const scene = $('scene').value;
    const surface = $('surface').value;
    const defaultPointer = hasTabPointer(scene) && surface === 'browser' ? 'locate' : 'gesture';
    $('pointer').value = pointerChoices[pointerGroup(scene, surface)] ?? defaultPointer;
    $('stream_fps').value = visualRates[visualRateGroup(scene, surface)];
}
const supportsPlanning = (scene, engine) => engine === 'direct' && ['auto','window','canvas','moving','buttons'].includes(scene);
const supportsVisualRate = (scene, engine, surface, pointer) => engine === 'direct'
    && (['auto','window'].includes(scene) || (scene === 'moving' && ['windows','browser'].includes(surface) && pointer === 'gesture'));
const isGestureBench = scene => scene === 'slider' || scene === 'path';
const supportsPointer = (scene, engine, surface) => engine === 'direct'
    && (['auto','window','buttons'].includes(scene) || (hasTabPointer(scene) && ['windows','browser'].includes(surface)));
const pointerLabels = {gesture:'Жесты Dexter',locate:'Одиночный клик'};
const seconds = ms => (ms/1000).toFixed(2).replace('.',',')+' с';
function state(text, kind='') {
    $('state').textContent = text;
    $('state').className = 'state '+kind;
}
async function post(path, body={}, headers={}, signal) {
    const response = await fetch('/api/'+path, {
        method:'POST',headers:{'Content-Type':'application/json','X-Tabrin-Panel':'desktop',...headers},body:JSON.stringify(body),signal
    });
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Проверьте параметры задачи');
    return data;
}
let attachment, preparingFile = false;
function clearFile() {
    attachment?.controller.abort();
    attachment = undefined;
    $('formFile').value = '';
    $('fileStatus').textContent = '';
    $('removeFile').hidden = true;
}
$('removeFile').onclick = clearFile;
$('formFile').onchange = () => {
    attachment?.controller.abort();
    const file = $('formFile').files?.[0];
    if (!file) return clearFile();
    const hwnd = Number($('hwnd').value);
    const label = $('hwnd').selectedOptions[0].textContent;
    $('removeFile').hidden = false;
    $('fileStatus').textContent = 'Проверяю окно…';
    const selection = {file, hwnd, controller:new AbortController()};
    attachment = selection;
    selection.ready = (async () => {
        try {
            if (file.size > 50*1024*1024) throw new Error('Файл превышает 50 МБ');
            const {key} = await post('skydrive/file-target',{hwnd,label},{},selection.controller.signal);
            if (!/^[a-f0-9]{64}$/.test(key)) throw new Error('Не удалось проверить окно');
            if (attachment === selection) $('fileStatus').textContent = file.name;
            return key;
        } catch (error) {
            if (attachment === selection) $('fileStatus').textContent = error.message;
            return null;
        }
    })();
};
async function prepareFile(task, selection) {
    const {file,hwnd} = selection;
    const key = await selection.ready;
    if (runInvalidated) return;
    if (!key || task.hwnd !== hwnd || attachment !== selection) throw new Error('Выберите окно и файл заново');
    if (!task.goal.includes(file.name)) throw new Error('Укажите в команде точное имя выбранного файла');
    const hash = new Uint8Array(await crypto.subtle.digest('SHA-256',await file.arrayBuffer()));
    if (runInvalidated) return;
    if (attachment !== selection) throw new Error('Выбор файла изменился');
    const response = await fetch('/api/files/uploads?name='+encodeURIComponent(file.name), {
        method:'POST',headers:{'X-Tabrin-Panel':'desktop','Content-Type':'application/octet-stream'},body:file,
        signal:selection.controller.signal
    });
    const info = await response.json();
    if (!response.ok || !/^[a-f0-9]{24}$/.test(info.id) || info.name !== file.name
        || info.bytes !== file.size || attachment !== selection) throw new Error('Не удалось проверить загрузку файла');
    task.file_id = info.id;
    task.file_sha256 = Array.from(hash, byte => byte.toString(16).padStart(2,'0')).join('');
    task.file_target = key;
}
function newRun() {
    try {
        const bytes = globalThis.crypto.getRandomValues(new Uint8Array(16));
        const key = Array.from(bytes, byte => byte.toString(16).padStart(2,'0')).join('');
        const preview = $('previewEnabled').checked;
        const interval = preview ? 1000/Number(normalizePreviewFps($('previewFps').value)) : 250;
        return {key,after:0,attempt:1,preview,interval};
    } catch { return undefined; }
}
const progressLabels = {
    start:'Подготовка задачи',window_ready:'Окно готово',request:'Ожидаем планировщика',
    first_token:'Модель начала отвечать',first_step:'Первый шаг готов',response:'Ответ планировщика получен',
    step:'Подготовка действия',prediction:'Dexter наводит курсор',prediction_end:'Наведение завершено',
    input_started:'Отправляем ввод',input:'Ввод отправлен',effect:'Проверка результата завершена',
    review:'Ожидаем подтверждения',clarify:'Ожидаем уточнения',stop:'Останавливаем задачу',end:'Завершаем задачу'
};
function clearFrame() {
    $('runPreview').hidden = true;
    $('runFrame').removeAttribute('src');
    $('frameInfo').textContent = '';
}
function invalidatePreview() {
    previewContext++;
    clearFrame();
}
const positiveInteger = value => Number.isSafeInteger(value) && value > 0;
function showFrame(frame, pressFrame) {
    const source = 'data:image/jpeg;base64,'+frame.jpeg;
    if ($('runFrame').getAttribute('src') !== source) $('runFrame').setAttribute('src',source);
    const age = Number.isFinite(frame.age_ms) ? Math.max(0,Math.round(frame.age_ms))+' мс' : 'неизвестен';
    const dexter = frame.source_number == null ? '' : ' · кадр потока Dexter №'+frame.source_number;
    const caption = $('frameInfo');
    caption.style.whiteSpace = pressFrame ? 'pre-line' : '';
    caption.textContent = 'Кадр №'+(frame.number ?? '—')+' · возраст '+age+dexter
        +(pressFrame ? '\nШаг '+pressFrame.step_id+' · нажатие по кадру №'+pressFrame.decision_frame_id
            +' (Dexter №'+pressFrame.source_number+')' : '');
    $('runPreview').hidden = false;
}
function watchProgress(run, onProgress) {
    const activeVersion = runVersion;
    const activeContext = previewContext;
    let active = true, timer, controller, sawAttempt = run.attempt === 1;
    let phase = 'Подготовка задачи', waitingPhase = '', done = '', fallback = '', app = '';
    let renderedAttempt = run.attempt, pressFrame, pressFrameConnection;
    const isCurrent = () => active && activeVersion === runVersion;
    async function poll() {
        if (!isCurrent()) return;
        if (!progressRequest) {
            const connection = previewConnection;
            controller = typeof AbortController === 'function' ? new AbortController() : undefined;
            const request = post('skydrive/progress',{after:run.after},{'X-Tabrin-Run':run.key},controller?.signal);
            progressRequest = request;
            try {
                const data = await request;
                if (!isCurrent()) return;
                const frame = data.frame;
                const showPreview = run.preview && !runInvalidated && data.state === 'running'
                    && activeContext === previewContext && previewConnected && connection === previewConnection
                    && typeof frame?.jpeg === 'string' && !!frame.jpeg;
                if (!showPreview || pressFrameConnection !== connection) pressFrame = undefined;
                const events = Array.isArray(data.events) ? [...data.events].sort((a,b) => a.seq-b.seq) : [];
                for (const event of events) {
                    if (!Number.isSafeInteger(event.seq) || event.seq <= run.after) continue;
                    run.after = event.seq;
                    if (Number.isInteger(event.attempt) && event.attempt < run.attempt) continue;
                    sawAttempt = true;
                    if (Number.isInteger(event.attempt) && event.attempt > renderedAttempt) {
                        clearFrame();
                        pressFrame = undefined;
                        waitingPhase = '';
                        renderedAttempt = event.attempt;
                    }
                    if (showPreview && (event.attempt == null || event.attempt === renderedAttempt)) {
                        if (event.event === 'input' || event.event === 'stop') pressFrame = undefined;
                        if (event.event === 'press_frame') {
                            pressFrame = [event.step_id,event.decision_frame_id,event.source_number].every(positiveInteger)
                                ? event : undefined;
                            pressFrameConnection = connection;
                        }
                    }
                    if (event.event === 'review' || event.event === 'clarify') waitingPhase = progressLabels[event.event];
                    if (Object.hasOwn(progressLabels,event.event)) phase = progressLabels[event.event];
                    if (event.event === 'input' || event.event === 'effect') {
                        const step = event.step_id > 0 ? ' · шаг '+event.step_id : '';
                        done = progressLabels[event.event]+step;
                    }
                    if (event.event === 'fallback') {
                        fallback = 'Переход на пакетный план · '+(event.reason || 'потоковый план недоступен');
                    }
                    if (event.event === 'window_ready' && event.selected_app) app = event.selected_app;
                }
                if (data.selected_app) app = data.selected_app;
                if (sawAttempt) {
                    const status = stopRequested || data.state === 'cancelled' ? 'Останавливаем задачу'
                        : data.state === 'waiting' ? waitingPhase || 'Ожидаем ответа'
                        : data.state === 'finished' ? 'Получаем результат' : phase;
                    const reportsAction = done.startsWith(status);
                    onProgress([reportsAction ? done : status,app,reportsAction ? '' : done,fallback].filter(Boolean).join('\n'));
                    if (showPreview) showFrame(frame, pressFrame);
                    else clearFrame();
                }
            } catch {
                pressFrame = undefined;
                if (isCurrent()) clearFrame();
            } finally {
                progressRequest = undefined;
                controller = undefined;
            }
        }
        if (isCurrent()) timer = setTimeout(poll,run.interval);
    }
    timer = setTimeout(poll,run.interval);
    return () => {
        active = false;
        clearTimeout(timer);
        controller?.abort();
        clearFrame();
    };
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
    const surface = $('surface').value;
    const pointer = $('pointer').value;
    const pointerAvailable = supportsPointer(scene, engine, surface);
    const showEngine = !['browser','stream'].includes(scene) && !bench;
    $('activeMode').textContent = [
        $('scene').selectedOptions[0].textContent,
        bench ? '' : $('model').value,
        showEngine ? $('engine').selectedOptions[0].textContent : '',
        bench ? pointerLabels.gesture : pointerAvailable ? pointerLabels[pointer] : ''
    ].filter(Boolean).join(' · ');
    $('send').disabled = !canSend($('goal').value);
    $('send').hidden = running;
    $('stop').hidden = !running;
    for (const control of document.querySelectorAll('#settings select, #settings button, #examples button')) control.disabled = running;
    const localSelected = $('voiceLocal').checked;
    $('goal').readOnly = scene === 'journey';
    $('voice').disabled = scene === 'journey' || (running && $('voiceMode').value === 'dictation') || (localSelected && !!speechProbe);
    const nativeLocal = supportsNativeLocal(nativeSpeech());
    const tabrinSupported = supportsTabrinSpeech();
    $('voiceLocal').disabled = running || (!nativeLocal && !tabrinSupported);
    $('voiceLocalHelp').textContent = !localSelected
        ? (tabrinSupported || nativeLocal ? 'При включении звук обрабатывается локально.' : 'Локальное распознавание недоступно.')
        : speechProbe ? 'Проверяем доступность локального Tabrin.'
        : tabrinSpeechAvailable ? 'Звук передаётся локальному Tabrin для распознавания.'
        : nativeLocal ? 'Используется локальное распознавание браузера. Нужен установленный русский пакет.'
        : 'Локальное распознавание недоступно. Можно ввести команду текстом.';
    const confirmationAvailable = supportsConfirmation(scene) && !continuation;
    $('confirmationSetting').hidden = !confirmationAvailable;
    $('askBeforeSend').disabled = running || !confirmationAvailable;
    $('previewEnabled').disabled = running || !!(continuation || approvalToken)
        || typeof globalThis.crypto?.getRandomValues !== 'function';
    $('previewRateSetting').hidden = !$('previewEnabled').checked;
    $('previewFps').disabled = $('previewRateSetting').hidden || $('previewEnabled').disabled;
    $('previewScope').textContent = scene === 'window' ? 'Захват ограничен выбранным окном.'
        : scene === 'auto' ? 'Показывается окно, выбранное для задачи.'
        : 'Показывается рабочая область исполнителя.';
    $('confirmationHint').textContent = $('askBeforeSend').checked
        ? 'Перед отправкой Windows спросит один раз в окне поверх приложений. Можно также написать «спроси».'
        : 'Системное подтверждение выключено. Однозначное сообщение может уйти сразу. Добавьте «спроси» в команду, чтобы включить окно Windows поверх приложений. Неоднозначности и замену черновика уточняем в панели.';
    $('engine').disabled = running || !showEngine || hasBenchSurface(scene);
    $('mode').disabled = running || direct || ['browser','stream'].includes(scene);
    if (direct) $('mode').value = 'batch';
    const planningAvailable = supportsPlanning(scene, engine);
    $('planning').disabled = running || !planningAvailable;
    $('planning').parentElement.hidden = !planningAvailable;
    const visualRateAvailable = supportsVisualRate(scene, engine, surface, pointer);
    const gestureRate = visualRateAvailable && pointer === 'gesture';
    $('defaultFps').textContent = gestureRate ? 'По умолчанию · 10 кадров/с' : 'Одиночный кадр';
    $('visualRateHint').textContent = gestureRate
        ? 'Потолок частоты кадров для жестов. Планирование настраивается отдельно.'
        : 'Частота кадров для визуального наведения. Планирование настраивается отдельно.';
    $('stream_fps').disabled = running || !visualRateAvailable;
    $('stream_fps').parentElement.hidden = !visualRateAvailable;
    $('win').hidden = scene !== 'window';
    $('fileSettings').hidden = scene !== 'window' || direct || !!(continuation || approvalToken);
    $('formFile').disabled = running || $('fileSettings').hidden || !$('hwnd').value;
    $('canvasSource').hidden = !hasBenchSurface(scene);
    $('target_count').parentElement.hidden = scene !== 'moving';
    $('target_count').disabled = running || scene !== 'moving';
    $('target_radius').disabled = running || scene !== 'moving';
    $('engine').parentElement.hidden = !showEngine;
    $('mode').parentElement.hidden = direct || !showEngine;
    $('pointer').disabled = running || !pointerAvailable;
    $('pointer').parentElement.hidden = !pointerAvailable;
    $('pointerHelp').textContent = visualRateAvailable
        ? 'Для жестов частота по умолчанию — 10 кадров/с.'
        : 'Жесты используют 10 кадров/с.';
    $('modelSettings').hidden = bench;
    $('scope').textContent = visualRateAvailable && scene !== 'moving'
        ? 'Dexter наводится по свежим кадрам. Поиск и выбор результата обрабатываются локально.'
        : {
        canvas:'Цифры нарисованы на холсте. Dexter видит только кадр, стенд независимо считает попадания.',
        moving:'Каждая кнопка движется по своей траектории. Засчитывается попадание в любую точку круга. Во вкладке доступны одиночный клик и жесты Dexter без движения мыши Windows.',
        buttons:'Стенд откроется в отдельном окне. Успех подтверждает сама страница.',
        journey:'Фиксированная команда для стенда из пяти действий. Модель самостоятельно выбирает путь.',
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
    clearFile();
    invalidatePreview();
    closeVoice();
    pendingRun = undefined;
    const token = continuation || approvalToken;
    const discardVersion = tokenRunVersion;
    followUp();
    document.querySelectorAll('.approval').forEach(el => el.remove());
    if (token && token !== usedToken) {
        $('discardNotice').textContent = '';
        const metrics = taskMetricsContext;
        discarding = post('skydrive/discard',{token}).then(data => {
            if (data.ok === true && data.cancelled === true && metrics && taskMetricsContext === metrics
                && runVersion === metrics.version && data.task_id === metrics.taskId) showTaskMetrics(data);
        }).catch(() => {
            if (runVersion === discardVersion) $('discardNotice').textContent = 'Сервер не подтвердил отзыв разрешения.';
        }).finally(() => { discarding = undefined; });
    }
}
function selectScene() {
    const scene = $('scene').value;
    const goal = $('goal');
    if (scene === 'journey' && !goal.readOnly) beforeJourneyGoal = goal.value;
    if (scene !== 'journey' && goal.readOnly) {
        goal.value = beforeJourneyGoal ?? '';
        beforeJourneyGoal = undefined;
    }
    clearTask();
    if (scene === 'stream') $('engine').value = 'dexter';
    if (scene === 'browser') $('engine').value = 'uia';
    const bench = isGestureBench(scene);
    if (hasBenchSurface(scene) || bench) $('engine').value = 'direct';
    if (hasBenchSurface(scene)) $('surface').value = benchSurfaces[scene];
    restoreSurfaceSettings();
    if (bench) {
        $('notice').textContent = '';
        state('Готов');
    }
    if (['window','auto','buttons'].includes(scene)) $('engine').value = readSetting('sky.engine') || 'direct';
    if (scene === 'window') windows();
    if (['stream','browser'].includes(scene)) $('mode').value = 'batch';
    if (bench || ['moving','journey'].includes(scene) || !$('goal').value || Object.values(examples).includes($('goal').value)) $('goal').value = examples[scene] || '';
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
        const saved = readSetting('sky.model.'+provider);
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
const metricValue = value => Number.isFinite(value) ? String(value) : 'нет данных';
function showTaskMetrics(data) {
    taskMetricsContext = typeof data.task_id === 'string' && data.task_id
        ? {taskId:data.task_id,version:runVersion} : undefined;
    $('taskMetrics').hidden = !data.task_id && ![data.attempt,data.task_ms,data.user_wait_ms,data.task_calls,data.task_tokens].some(Number.isFinite);
    $('task_ms').textContent = Number.isFinite(data.task_ms) ? seconds(data.task_ms) : 'нет данных';
    $('user_wait_ms').textContent = Number.isFinite(data.user_wait_ms) ? seconds(data.user_wait_ms) : 'нет данных';
    $('task_calls').textContent = metricValue(data.task_calls);
    $('task_tokens').textContent = metricValue(data.task_tokens);
    const trace = [];
    if (Number.isInteger(data.attempt)) trace.push('Попытка '+data.attempt);
    if (data.task_id) trace.push('Задача '+data.task_id);
    $('taskTrace').hidden = !trace.length;
    $('taskTrace').textContent = trace.join(' · ');
}
function showRoleMetrics(data) {
    const roles = [
        ['Планировщик',data.planner_calls,data.planner_tokens ?? (data.decision_calls === 0 ? data.tokens : null)],
        ['Выбор действия',data.decision_calls,data.decision_tokens],
        ['Dexter',data.dexter_calls,data.dexter_tokens]
    ];
    const container = $('roleMetrics');
    container.replaceChildren();
    for (const [label,calls,tokens] of roles) {
        if (Number.isFinite(calls) || Number.isFinite(tokens)) {
            container.append(element('p',label+' · запросы '+metricValue(calls)+' · токены '+metricValue(tokens)));
        }
    }
    container.append(element('p','Стоимость · нет данных'));
    container.hidden = false;
}
function showTimeline(data) {
    const timeline = $('runTimeline');
    const events = Array.isArray(data.events) ? data.events.filter(entry => Number.isFinite(entry.ms)) : [];
    const duration = Math.max(1,data.total_ms,...events.map(entry => entry.ms));
    timeline.replaceChildren();
    for (const [label,kind,startEvent,endEvent] of [
        ['Модель','model','request','response'],
        ['Dexter','dexter','prediction','prediction_end'],
        ['Ввод','input','input_started','input']
    ]) {
        const starts = [];
        const track = element('div','','timelineTrack '+kind);
        const intervals = [];
        for (const {event,ms} of events) {
            if (event === startEvent) starts.push(ms);
            if (event !== endEvent || !starts.length) continue;
            const start = starts.shift();
            if (ms < start) continue;
            const text = Math.round(start)+'–'+Math.round(ms)+' мс';
            intervals.push(text);
            const bar = element('span','');
            bar.title = text;
            bar.style.left = 100*start/duration+'%';
            bar.style.width = 100*(ms-start)/duration+'%';
            track.append(bar);
        }
        if (intervals.length) {
            track.setAttribute('role','img');
            track.setAttribute('aria-label',label+' · '+intervals.join(', '));
            timeline.append(element('small',label),track);
        }
    }
    timeline.hidden = !timeline.children.length;
    if (!timeline.hidden) {
        timeline.prepend(element('p','Интервалы от начала попытки · '+seconds(duration),'hint'));
    }
}
function verifyJourneyTrace(steps, attempts, field) {
    if (steps.length !== attempts.length || !Number.isInteger(field.off_target) || field.off_target < 0) return false;
    let progress = 0, detour = false, offTarget = 0;
    for (const [index,attempt] of attempts.entries()) {
        const step = steps[index];
        if (progress === 5 || step?.source !== 'dexter' || typeof step.choice !== 'string' || !step.choice.trim()
            || typeof attempt?.label !== 'string') return false;
        const {kind,label} = attempt;
        const changed = kind !== 'miss';
        if (changed !== Boolean(label.trim()) || step.verified !== changed) return false;
        if (changed) {
            if (detour ? kind !== 'back' : kind !== 'advance' && kind !== 'detour') return false;
            detour = kind === 'detour';
            if (kind === 'advance') progress++;
            if (label !== step.choice) offTarget++;
        }
        if (attempt.progress !== progress) return false;
    }
    const recovered = attempts.length > 5 || offTarget > 0;
    return progress === 5 && offTarget === field.off_target
        && field.first_pass === !recovered && field.recovered === recovered;
}
function showJourneyAttempts(reply, attempts, steps) {
    const kinds = {advance:'Переход',detour:'Тупик',back:'Возврат',miss:'Промах'};
    attempts.forEach((attempt,index) => {
        const details = ['Клик '+(index+1)];
        if (typeof attempt?.label === 'string' && attempt.label.trim()) {
            const choice = steps[index]?.choice;
            if (typeof choice === 'string' && choice.trim() && choice !== attempt.label) {
                details.push('выбрано «'+choice+'»','нажато «'+attempt.label+'»');
            } else details.push(attempt.label);
        }
        const kind = attempt?.kind;
        if (Object.hasOwn(kinds,kind)) details.push(kinds[kind]);
        if (Number.isInteger(attempt?.progress)) details.push(attempt.progress+' из 5');
        if (Number.isFinite(attempt?.ms)) details.push(Math.round(attempt.ms)+' мс');
        reply.append(element('small',details.join(' · ')));
    });
}
function show(data, reply, interrupted, requestedFps) {
    const moving = data.scene === 'moving';
    const movingComplete = moving && data.completed === true;
    const field = data.field;
    const order = Array.isArray(field?.order) ? field.order : null;
    const attempts = Array.isArray(field?.attempts) ? field.attempts : [];
    const journey = data.scene === 'journey';
    const journeySuccess = journey && data.ok === true && data.verified === true && data.completed === true
        && !interrupted && !data.error && data.error_code !== 'stopped' && !data.review && !data.clarify
        && field?.ok === true && field.progress === 5 && field.required === 5
        && verifyJourneyTrace(data.steps,attempts,field);
    const journeyTitle = journeySuccess ? 'Маршрут пройден · 5 из 5' : 'Маршрут не подтверждён';
    const targetCount = field?.target_count;
    const score = (order?.length ?? '—')+' из '+(targetCount ?? '—');
    const completedTitle = 'Серия завершена · '+score;
    const spent = data.steps.reduce((sum, step) => sum + (Number.isFinite(step.ms) ? step.ms : 0),0);
    $('total').textContent = seconds(data.total_ms);
    $('think').textContent = seconds(data.llm_ms);
    $('calls').textContent = data.calls.length;
    $('tokens').textContent = metricValue(data.tokens);
    showTaskMetrics(data);
    showRoleMetrics(data);
    showTimeline(data);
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
    if (data.stream_fallback) details.push(data.stream_fallback_reason || data.fallback_reason || 'Потоковый план недоступен');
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
    const effectTitles = {
        history:'Сообщение появилось в истории',appeared:'Нужный элемент появился',gone:'Элемент исчез',
        drawing:'Рисунок проверен на холсте',
    };
    const finalEffect = !journey && !interrupted && !movingComplete && !data.review && !data.clarify;
    const verifiedEffect = finalEffect && data.ok && data.verified === true && Object.hasOwn(effectTitles, data.effect);
    const unknownEffect = finalEffect && data.effect === 'unknown' && data.verified === false;
    const stopped = data.error_code === 'stopped';
    const effectError = (unknownEffect || verifiedEffect) && data.error;
    const unverifiedFinal = unknownEffect && !stopped && !effectError;
    const unverifiedTitle = 'Результат не подтверждён';
    const fallbackTitle = journey ? data.clarify ? 'Нужно уточнение' : data.review ? 'Подтвердите действие' : data.error || journeyTitle
        : data.ok ? result[data.scene] : data.clarify ? 'Нужно уточнение' : data.error || (moving ? 'Серия не пройдена' : '');
    const effectTitle = unverifiedFinal ? unverifiedTitle : verifiedEffect ? effectTitles[data.effect] : fallbackTitle;
    const title = interrupted ? 'Продолжение отменено' : stopped || effectError ? data.error || 'Остановлено'
        : movingComplete ? completedTitle : effectTitle;
    const titleError = stopped || effectError || (journey && !journeySuccess && !data.review && !data.clarify) || !(data.ok || data.clarify || movingComplete || unverifiedFinal);
    reply.replaceChildren(element('strong',title,titleError ? 'error' : ''));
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
        const draw = step.action === 'draw';
        const tool = step.action === 'tool';
        const label = step.action === 'select' ? [step.changed === false ? 'Уже выбрано' : 'Выбор',step.label].filter(Boolean).join(' · ')
            : draw ? ['Рисование',step.label].filter(Boolean).join(' · ')
            : tool ? [step.changed === false ? 'Уже выбран' : 'Инструмент',step.label].filter(Boolean).join(' · ')
            : journey ? ['Клик',step.label].filter(Boolean).join(' · ')
            : gesture ? ['Жест',step.label].filter(Boolean).join(' · ')
            : {reuse:'Поиск уже заполнен',launch:'Chromium',focus:'Окно · '+step.label,fill:'Ввод · '+step.label,click:'Нажатие · '+step.label,scroll:'Прокрутка',attach:'Вложение · '+step.label,select:'Выбор · '+step.label}[step.action];
        const row = element('div',label || 'Кнопка «'+step.label+'»',gesture ? 'entry gesture' : 'entry');
        const details = [];
        if (draw) {
            details.push('Траектория Tabrin');
            if (Number.isFinite(step.points)) details.push('точек '+step.points);
        } else if (step.source === 'dexter' || step.source === 'dexter_gesture') {
            const source = tool ? 'Наведение Dexter' : gesture ? 'Жесты Dexter' : 'Dexter';
            details.push(Number.isFinite(step.prediction_ms) ? source+' '+Math.round(step.prediction_ms)+' мс' : source);
        }
        if ((tool && step.source === 'uia') || ['uia_fallback','uia_select','uia_file','uia_date'].includes(step.source)) details.push('UIA');
        if (Number.isFinite(step.presses)) details.push('Нажатия '+step.presses);
        if (Number.isFinite(step.scroll_ticks)) details.push('Шаги прокрутки '+step.scroll_ticks);
        if (gesture && step.verified === false) details.push(movingComplete ? 'Промах' : 'Без подтверждения');
        if (Number.isFinite(step.ms)) details.push((step.verified ? '✓ ' : '')+Math.round(step.ms)+' мс');
        else if (step.verified) details.push('✓');
        const telemetry = element('span',details.join(' · '));
        if (draw || tool) telemetry.style.whiteSpace = 'normal';
        row.append(telemetry);
        reply.append(row);
    }
    const parts = [];
    if (!isGestureBench(data.scene) && data.model) parts.push(data.model);
    const drew = data.steps.some(step => step.action === 'draw');
    if (drew) {
        const tools = data.steps.filter(step => step.action === 'tool');
        if (tools.some(step => step.source === 'dexter')) parts.push('Наведение на инструмент — Dexter');
        if (tools.some(step => step.source === 'uia')) parts.push('Проверка инструмента — UIA');
        parts.push('Траектория — Tabrin');
    } else if (data.scene !== 'browser') {
        const engine = {direct:'Dexter напрямую',dexter:'Dexter + UIA',uia:'Windows UIA'}[data.engine];
        if (engine) parts.push(engine);
    }
    if (!drew && pointerLabels[data.pointer]) parts.push(pointerLabels[data.pointer]);
    if (data.lookup_ms != null) parts.push('Локальный поиск '+Math.round(data.lookup_ms)+' мс');
    if (data.surface) parts.push(data.surface === 'windows' ? 'Мышь Windows' : 'Вкладка стенда');
    if (Number.isInteger(targetCount)) parts.push('Попадания '+score);
    if (order) parts.push('Порядок попаданий '+(order.join(' → ') || '—'));
    if (Number.isFinite(field?.misses)) parts.push('Промахи '+field.misses);
    if (journey) {
        const progress = Number.isInteger(field?.progress) && field.progress >= 0 && field.progress <= 5 ? field.progress : '—';
        parts.push('Выполнено '+progress+' из 5');
        for (const [key,label] of [['extra_clicks','Лишние клики'],['wrong_turns','Ошибки выбора'],['returns','Возвраты']]) {
            if (Number.isInteger(field?.[key])) parts.push(label+' '+field[key]);
        }
        if (Number.isInteger(field?.off_target) && field.off_target >= 0) parts.push('Отклонения от выбора '+field.off_target);
        if (journeySuccess && field.first_pass === true
            && field.misses === 0 && field.extra_clicks === 0 && field.wrong_turns === 0 && field.returns === 0) parts.push('С первой попытки');
        if (journeySuccess && field.recovered === true) parts.push(attempts.length > 5 ? 'С исправлением' : 'С отклонением');
        if (Number.isInteger(field?.seed) && field.seed >= 0 && field.seed <= 2147483647) parts.push('Seed '+field.seed);
        if (typeof field?.run_id === 'string' && field.run_id) parts.push('Прогон '+field.run_id);
    }
    if (Number.isFinite(field?.diameter_px)) parts.push('Диаметр '+field.diameter_px.toLocaleString('ru-RU')+' px');
    if (moving && (data.pointer === 'gesture' || Number.isFinite(requestedFps))) {
        const rate = data.stream_fps ?? requestedFps;
        if (Number.isFinite(rate)) parts.push('Заданный потолок '+(rate || 10)+' кадров/с');
        const gestures = data.steps.filter(step => step.action === 'gesture' || step.source === 'dexter_gesture');
        const rates = gestures.filter(step => Number.isFinite(step.stream_fps) && step.stream_fps > 0
            && (step.stream_frames == null || step.stream_frames > 1)).map(step => step.stream_fps);
        parts.push('Замеры FPS '+rates.length+' из '+gestures.length);
        if (rates.length) {
            const average = rates.reduce((sum, fps) => sum + fps,0)/rates.length;
            parts.push('Средняя фактическая частота '+average.toLocaleString('ru-RU',{maximumFractionDigits:1})+' кадров/с');
        } else {
            parts.push('Нет измеримых интервалов между кадрами');
        }
    }
    if (data.input_sent && !movingComplete && !journeySuccess) parts.push('Ввод уже отправлен. Не повторяйте');
    else if (unknownEffect) parts.push('Не повторяйте действие.');
    reply.append(element('small',parts.join(' · ')));
    if (journey) showJourneyAttempts(reply,attempts,data.steps);
    if (movingComplete) showMovingSummary(data,reply,attempts,order,targetCount);
    if (moving || attempts.some(attempt => Number.isFinite(attempt?.distance_px))) {
        attempts.forEach((attempt,index) => {
            const details = ['Попытка '+(index+1)];
            if (Number.isFinite(attempt?.expected)) details.push('цель '+attempt.expected);
            if (Number.isFinite(attempt?.button)) details.push('нажата '+attempt.button);
            if (attempt?.button === null) details.push('мимо');
            if (Number.isFinite(attempt?.distance_px)) details.push('до центра цели '+attempt.distance_px.toLocaleString('ru-RU')+' px');
            const pressNumber = data.steps[index]?.press_frame_number;
            if (movingComplete && positiveInteger(pressNumber)) details.push('Кадр нажатия Dexter №'+pressNumber);
            reply.append(element('small',details.join(' · ')));
        });
    }
    if (stopped || effectError) state('Остановлено','bad');
    else if (unverifiedFinal) state(unverifiedTitle,'ask');
    else if (movingComplete) state(completedTitle,data.ok ? 'series' : 'series ask');
    else if (journey && !data.review && !data.clarify) state(journeyTitle,journeySuccess ? 'series' : 'series ask');
    else if (data.verified === false && data.ok) state('Проверьте результат','ask');
    else state(data.ok ? 'Выполнено' : data.clarify ? 'Нужен выбор' : 'Остановлено',data.ok ? '' : data.clarify ? 'ask' : 'bad');
    if (!interrupted && data.ok && data.review) {
        const {target,label,text,action,token,replace,send_after_fill} = data.review;
        state('Подтверждение','ask');
        const verb = replace ? 'Заменить черновик' : 'Заполнить';
        const description = action === 'fill'
            ? verb+' «'+label+'» текстом «'+text+'»'+(send_after_fill ? ' и отправить сообщение' : '')
            : 'Нажать «'+label+'»';
        reply.append(element('strong',target),element('p',description));
        if (data.review.draft) reply.append(element('p','Текст сообщения «'+data.review.draft+'»'));
        const actions = element('div','','controls approval');
        const approveLabel = action === 'fill'
            ? send_after_fill ? 'Ввести и отправить' : replace ? 'Заменить черновик' : 'Ввести текст'
            : label;
        for (const approve of [true,false]) {
            const button = element('button',approve ? approveLabel : 'Отменить',approve ? 'primary' : '');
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
            update();
            state('Отменено');
        }
        return;
    }
    if (stopRequested) return;
    stopRequested = true;
    runInvalidated = true;
    clearFrame();
    state('Остановка','busy');
    if (preparingFile) {
        clearFile();
        return;
    }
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
async function sendGoal(goal, clearGoal = true, speechTiming) {
    const scene = $('scene').value;
    if (scene === 'journey' && !continuation) goal = examples.journey;
    if (!canSend(goal)) return;
    if (continuation) {
        await submit({token:continuation,answer:speechTiming ? spokenChoice(goal) : goal}, undefined, clearGoal, speechTiming);
        return;
    }
    if (isGestureBench(scene)) {
        await submit({scene,goal,engine:'direct',mode:'batch',planning:'batch',pointer:'gesture',surface:'windows'}, undefined, clearGoal, speechTiming);
        return;
    }
    const task = Object.fromEntries(['provider','model','scene','mode','engine'].map(id => [id,$(id).value.trim()]));
    task.goal = goal;
    if (supportsConfirmation(task.scene)) task.confirmation = $('askBeforeSend').checked ? 'ask' : 'auto';
    if (supportsPlanning(task.scene, task.engine)) task.planning = $('planning').value;
    if (task.scene === 'window') task.hwnd = Number($('hwnd').value);
    if (hasBenchSurface(task.scene)) task.surface = $('surface').value;
    if (task.scene === 'moving') {
        task.target_count = Number($('target_count').value);
        task.target_radius = Number($('target_radius').value);
    }
    if (task.scene === 'journey') Object.assign(task,{engine:'direct',mode:'batch',planning:'batch',pointer:'locate'});
    if (supportsPointer(task.scene, task.engine, task.surface)
        && (task.surface !== 'browser' || Object.hasOwn(pointerChoices,pointerGroup(task.scene, task.surface)))) {
        task.pointer = $('pointer').value;
    }
    if (supportsVisualRate(task.scene, task.engine, task.surface, task.pointer)) task.stream_fps = Number($('stream_fps').value);
    if (task.scene === 'auto' && lastFocus && Date.now() < lastFocus.until) task.previous_app = lastFocus.app;
    await submit(task, undefined, clearGoal, speechTiming);
}
function showSpeechTiming(timing, data) {
    const metrics = $('voiceTiming');
    metrics.hidden = !timing;
    if (!timing) return;
    const speechEnd = Number.isFinite(timing.ended) && timing.ended <= timing.final ? Math.round(timing.final-timing.ended)+' мс' : 'нет данных';
    const request = Number.isFinite(timing.request) ? Math.round(timing.request-timing.final)+' мс' : 'нет данных';
    const firstInput = Number.isFinite(data.first_action_ms) ? Math.round(data.first_action_ms)+' мс' : 'нет данных';
    metrics.textContent = 'Голосовая сессия '+timing.id+' · конец речи → текст '+speechEnd
        +' · текст → запрос '+request+' · первый ввод от старта задачи '+firstInput;
}
async function submit(task, display, clearGoal = true, speechTiming) {
    if (running) return;
    closeVoice();
    running = true;
    runVersion++;
    $('discardNotice').textContent = '';
    stopRequested = false;
    runInvalidated = false;
    const revision = goalRevision;
    const run = task.token ? pendingRun : newRun();
    if (task.token && run) run.attempt++;
    if (continuation || approvalToken || task.token) clearTask(task.token);
    update();
    state('В работе','busy');
    message(display || task.goal || task.answer || (task.approve ? 'Подтверждаю' : 'Отменить'),true);
    const reply = message('Подготовка задачи…');
    const start = performance.now();
    let progress = 'Выполняю команду';
    const renderProgress = () => {
        reply.textContent = progress+' · '+seconds(performance.now()-start);
    };
    const timer = setInterval(renderProgress,250);
    try {
        if (discarding) await discarding;
        if (stopping) await stopping;
        let data = {cancelled:true};
        if (!runInvalidated && attachment && !task.token) {
            progress = 'Проверяю вложение';
            preparingFile = true;
            try {
                const signal = attachment.controller.signal;
                await Promise.race([prepareFile(task, attachment),new Promise(resolve => {
                    signal.addEventListener('abort',resolve,{once:true});
                })]);
                if (signal.aborted || !task.file_id) runInvalidated = true;
                else clearFile();
            } catch (error) {
                if (!runInvalidated) throw error;
            } finally {
                preparingFile = false;
            }
            progress = 'Выполняю команду';
        }
        if (!runInvalidated) {
            const headers = run ? {'X-Tabrin-Run':run.key} : {};
            if (run?.preview) headers['X-Tabrin-Preview'] = '1';
            if (speechTiming) speechTiming.request = performance.now();
            const request = post('skydrive/run',task,headers);
            if (run) activeProgress = watchProgress(run,text => { progress = text; renderProgress(); });
            data = await request;
        }
        showSpeechTiming(speechTiming,data);
        if (data.cancelled) {
            state('Отменено');
            reply.textContent='Действие отменено.';
            if (data.attempt != null || data.task_id || Number.isFinite(data.task_ms)) showTaskMetrics(data);
            return;
        }
        followUp(data);
        const interrupted = runInvalidated && !!(continuation || approvalToken);
        if (!interrupted && (continuation || approvalToken)) pendingRun = run;
        try {
            show(data, reply, interrupted, task.stream_fps);
        } finally {
            if (interrupted) clearTask();
        }
        if (clearGoal && task.scene !== 'journey' && revision === goalRevision && (data.ok || data.clarify)) $('goal').value = '';
    } catch (e) {
        state('Нет подтверждения','bad');
        reply.textContent = e.message+' · Проверьте окно перед повтором.';
    } finally {
        clearInterval(timer);
        activeProgress?.();
        activeProgress = undefined;
        running = false;
        update();
    }
}
const normalizedSpeech = text => text.toLocaleLowerCase('ru-RU').replace(/^[\p{P}\s]+|[\p{P}\s]+$/gu,'');
function spokenChoice(text) {
    if (!continuationChoices.length) return text;
    const phrase = normalizedSpeech(text);
    const matches = continuationChoices.map((choice,index) => ({choice,index}))
        .filter(({choice}) => typeof choice?.name === 'string' && normalizedSpeech(choice.name) === phrase);
    if (matches.length) return matches.length === 1 ? '#'+(matches[0].index+1) : text;

    const ordinals = ['первый','второй','третий','четвёртый','пятый','шестой','седьмой','восьмой'];
    const ordinalIndex = value => {
        const index = ordinals.indexOf(value.replace(/\s+вариант$/u,'').replace('четвертый','четвёртый'));
        return index < continuationChoices.length ? index : -1;
    };
    const index = ordinalIndex(phrase);
    if (index >= 0) return '#'+(index+1);

    const correction = phrase.split(/(?:\s*,\s*|\s+)нет(?:\s*,\s*|\s+)/u);
    if (correction.length !== 2) return text;
    const [rejected,selected] = correction.map(ordinalIndex);
    return rejected >= 0 && selected >= 0 && rejected !== selected ? '#'+(selected+1) : text;
}
function voiceState(listening, status = '') {
    const hold = $('voiceMode').value === 'hold';
    const label = hold ? listening ? 'Отпустите кнопку микрофона' : 'Удерживать для голосовой команды'
        : listening ? 'Выключить микрофон' : 'Включить микрофон';
    $('voice').setAttribute('aria-pressed',String(listening));
    $('voice').setAttribute('aria-label',label);
    $('voice').title = label;
    $('voiceStatus').textContent = status;
    $('voicePreview').textContent = '';
    $('voiceEdit').hidden = true;
}
function closeVoice(status = '') {
    const session = recognition;
    if (!session) return;
    recognition = undefined;
    if (session.permission) session.permission.status.removeEventListener('change',session.checkPermission);
    voiceState(false,status);
    if (!session.ended) {
        try { session.speech.abort(); } catch {}
    }
}
function saveVoiceDraft(text, interrupt, status) {
    $('goal').value = text.slice(0,$('goal').maxLength);
    goalRevision++;
    if (interrupt && (running || continuation || approvalToken) && !runInvalidated) void stop();
    $('voiceStatus').textContent = status;
    update();
}
function finishSpeech(session) {
    session.checkPermission?.();
    if (recognition !== session) return;
    const {text,mode,correctionVersion,timing} = session;
    closeVoice('Микрофон выключен.');
    if (!text || (correctionVersion != null && correctionVersion !== runVersion)) return;
    if (mode === 'dictation') {
        saveVoiceDraft(text,false,'Микрофон выключен.');
    } else if (normalizedSpeech(text) === 'стоп') {
        void stop();
    } else if (correctionVersion != null) {
        saveVoiceDraft(text,true,'Исправление сохранено в поле. Для запуска отправьте его вручную.');
    } else if (!canSend(text) || text.length > $('goal').maxLength) {
        const status = 'Голосовая команда не отправлена. Проверьте настройки и длину команды.';
        if (!$('goal').value) saveVoiceDraft(text,false,status);
        else $('voiceStatus').textContent = status;
    } else {
        void sendGoal(text,false,timing);
    }
}
function confirmAudio(kind) {
    return confirm(kind === 'tabrin' ? 'Звук передаётся локальному Tabrin для распознавания. Включить микрофон?'
        : kind === 'native-local' ? 'Распознавание будет работать только на устройстве. Включить микрофон?'
        : 'Браузер может передавать звук своей службе распознавания. Разрешить включение микрофона?');
}
function localVoiceFailure(event) {
    let message = 'Локальный Tabrin не завершил распознавание.';
    if (event?.reason === 'permission-revoked') message = 'Доступ к микрофону отозван.';
    else if (event?.error === 'not-allowed') message = 'Браузер не разрешил доступ к микрофону.';
    else if (event?.reason === 'device-missing') message = 'Микрофон не найден.';
    else if (event?.reason === 'device-lost') message = 'Микрофон отключён или недоступен.';
    else if (event?.error === 'audio-capture') message = 'Не удалось получить звук с микрофона.';
    else if (event?.reason === 'socket-closed' || event?.reason === 'socket-error') message = 'Прервано соединение с локальным Tabrin.';
    else if (event?.error === 'no-speech') message = 'Речь не распознана.';
    else if (event?.reason === 'busy') message = 'Локальное распознавание сейчас занято.';
    return message+' Можно повторить попытку или ввести текст.';
}
function watchVoicePermission(session, event) {
    if (!event.permission) return;
    if (!session.permission) {
        session.permission = event.permission;
        session.checkPermission = () => {
            if (recognition !== session) return;
            if (session.permission.revoked) {
                closeVoice(localVoiceFailure({reason:'permission-revoked'}));
            }
        };
        session.permission.status.addEventListener('change',session.checkPermission);
    }
    session.checkPermission();
}
function startVoice(mode, hold) {
    if ($('scene').value === 'journey') return;
    const provider = voiceProvider();
    if (!provider) {
        $('goal').focus();
        $('voiceStatus').textContent = speechProbe ? 'Проверяем доступность локального Tabrin.'
            : $('voiceLocal').checked ? 'Локальное распознавание недоступно. Можно ввести команду текстом.'
            : 'Распознавание недоступно в этом браузере. Для диктовки Windows нажмите Win + H.';
        return;
    }
    const {Speech,kind} = provider;
    const held = mode === 'hold';
    if (held ? holdConsent !== kind : !confirmAudio(kind)) return;
    let speech;
    try {
        speech = new Speech();
        if (kind === 'native-local') {
            speech.processLocally = true;
            if (speech.processLocally !== true) throw new Error('Local speech unavailable');
        }
    } catch {
        $('voiceStatus').textContent = kind === 'browser' ? 'Микрофон не запустился. Можно ввести команду текстом.'
            : 'Локальное распознавание не запустилось. Можно ввести команду текстом.';
        return;
    }
    const session = {speech,mode,hold,released:!held,ended:false,text:'',serverSeq:-1,
        correctionVersion:running ? runVersion : null, timing:{id:++voiceSequence}};
    recognition = session;
    speech.lang = 'ru-RU';
    speech.continuous = false;
    speech.interimResults = mode !== 'dictation';
    speech.onspeechend = event => {
        if (recognition !== session) return;
        const now = performance.now();
        if (Number.isFinite(event?.speechEndTime) && event.speechEndTime >= 0 && event.speechEndTime <= now) {
            session.timing.ended = event.speechEndTime;
        } else if (kind !== 'tabrin') session.timing.ended = now;
    };
    speech.onresult = event => {
        if (recognition !== session || session.timing.final != null) return;
        const results = Array.from(event.results);
        const final = results.length > 0 && results.every(result => result.isFinal);
        if (kind === 'tabrin') {
            if (typeof event.session !== 'string' || !event.session || !Number.isSafeInteger(event.seq) || event.seq < 0
                || (session.serverId != null && session.serverId !== event.session)
                || event.seq < session.serverSeq || (!final && event.seq === session.serverSeq)) return;
            session.serverId = event.session;
            session.serverSeq = event.seq;
            watchVoicePermission(session,event);
            if (recognition !== session) return;
        }
        session.text = results.map(result => result[0].transcript).join(' ').trim();
        if (!final) {
            $('voicePreview').textContent = session.text;
            $('voiceEdit').hidden = !session.text;
            return;
        }
        session.timing.final = performance.now();
        if (Number.isFinite(event.speechEndTime) && event.speechEndTime >= 0 && event.speechEndTime <= session.timing.final) {
            session.timing.ended = event.speechEndTime;
        }
        if (session.released) finishSpeech(session);
        else {
            $('voicePreview').textContent = session.text;
            $('voiceEdit').hidden = !session.text;
        }
    };
    speech.onerror = event => {
        if (recognition !== session) return;
        const status = kind === 'tabrin'
            ? localVoiceFailure(event)
            : kind === 'native-local' && event?.error === 'language-not-supported'
                ? 'Русский пакет локального распознавания недоступен.'
                : 'Распознавание прервано. Проверьте доступ к микрофону или введите текст.';
        closeVoice(status);
    };
    speech.onend = () => {
        if (recognition !== session) return;
        session.ended = true;
        if (held && !session.released && session.timing.final != null) {
            $('voiceStatus').textContent = 'Микрофон выключен. Отпустите кнопку, чтобы отправить фразу.';
        } else {
            closeVoice('Микрофон выключен.');
        }
    };
    const audioStatus = kind === 'tabrin' ? 'Микрофон включён. Звук передаётся локальному Tabrin.' : 'Микрофон включён.';
    const status = audioStatus+(running ? ' Скажите «стоп» или продиктуйте исправление.' : ' Скажите одну фразу.');
    speech.onaudiostart = () => {
        if (recognition === session && (!held || !session.released)) $('voiceStatus').textContent = status;
    };
    speech.onaudioend = () => {
        if (recognition === session) $('voiceStatus').textContent = 'Микрофон выключен. Завершаем распознавание.';
    };
    voiceState(true,'Запускаем распознавание.');
    try { speech.start(); } catch {
        closeVoice('Микрофон не запустился. Можно ввести команду текстом.');
    }
}
const holdKey = event => event.code && event.code !== 'Unidentified' ? event.code : event.key+'@'+event.location;
const ownsHold = (type,id) => recognition?.hold?.type === type && recognition.hold.id === id;
function releaseVoice(type,id) {
    const session = recognition;
    if (!ownsHold(type,id) || session.released) return;
    session.released = true;
    if (session.timing.final != null) finishSpeech(session);
    else {
        $('voiceStatus').textContent = 'Завершаем распознавание.';
        try { session.speech.stop(); } catch { closeVoice('Микрофон выключен.'); }
    }
}
function cancelHeldVoice() {
    if (recognition?.hold) closeVoice('Микрофон выключен. Фраза отменена.');
}
function cancelPointerHold(event) {
    if (ownsHold('pointer',event.pointerId) && !recognition.released) cancelHeldVoice();
}
$('voice').onclick = () => {
    if ($('scene').value === 'journey') return;
    const mode = $('voiceMode').value;
    if (mode === 'hold') {
        const provider = voiceProvider();
        if (!provider) startVoice(mode);
        else if (holdConsent !== provider.kind && confirmAudio(provider.kind)) {
            holdConsent = provider.kind;
            $('voiceStatus').textContent = 'Удерживайте кнопку микрофона, чтобы произнести команду.';
        }
        return;
    }
    if (recognition) { closeVoice('Микрофон выключен.'); return; }
    if (running && mode === 'dictation') return;
    startVoice(mode);
};
$('voice').onpointerdown = event => {
    if ($('voiceMode').value !== 'hold' || !holdConsent || (recognition && !recognition.released)
        || event.button !== 0 || !event.isPrimary) return;
    closeVoice();
    $('voice').setPointerCapture(event.pointerId);
    startVoice('hold',{type:'pointer',id:event.pointerId});
};
$('voice').onpointerup = event => {
    if (event.isPrimary && event.button === 0) releaseVoice('pointer',event.pointerId);
};
$('voice').onpointercancel = cancelPointerHold;
$('voice').onlostpointercapture = cancelPointerHold;
$('voice').onblur = cancelHeldVoice;
$('voice').onkeydown = event => {
    if ($('voiceMode').value !== 'hold' || !holdConsent || ![' ','Enter'].includes(event.key)) return;
    event.preventDefault();
    if (!event.repeat && (!recognition || recognition.released)) {
        closeVoice();
        startVoice('hold',{type:'key',id:holdKey(event)});
    }
};
$('voice').onkeyup = event => {
    if (!recognition?.hold || ![' ','Enter'].includes(event.key)) return;
    event.preventDefault();
    releaseVoice('key',holdKey(event));
};
$('voiceEdit').onclick = () => {
    recognition?.checkPermission?.();
    if (!recognition?.text) return;
    const {text,correctionVersion} = recognition;
    closeVoice();
    saveVoiceDraft(text,running || correctionVersion === runVersion,'Микрофон выключен. Исправьте текст перед запуском.');
    $('goal').focus();
};
function resetVoiceSettings() {
    closeVoice('Микрофон выключен.');
    holdConsent = undefined;
    voiceState(false,'Микрофон выключен.');
    update();
}
$('voiceMode').onchange = resetVoiceSettings;
$('voiceLocal').onchange = () => {
    void checkLocalSpeech();
    resetVoiceSettings();
};
function settingsChanged() {
    invalidatePreview();
    closeVoice('Микрофон выключен.');
    update();
}
for (const id of ['mode','planning']) $(id).onchange = settingsChanged;
$('stream_fps').onchange = () => {
    visualRates[visualRateGroup($('scene').value, $('surface').value)] = $('stream_fps').value;
    settingsChanged();
};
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
    restoreSurfaceSettings();
    settingsChanged();
};
$('pointer').onchange = () => {
    pointerChoices[pointerGroup($('scene').value, $('surface').value)] = $('pointer').value;
    settingsChanged();
};
window.addEventListener('blur',cancelHeldVoice);
window.addEventListener('offline',() => {
    previewConnected = false;
    previewConnection++;
    clearFrame();
});
window.addEventListener('online',() => {
    previewConnected = true;
    previewConnection++;
});
window.addEventListener('pagehide',() => {
    cancelSpeechProbe();
    closeVoice();
    activeProgress?.();
    activeProgress = undefined;
});
$('goal').oninput = () => {
    closeVoice('Микрофон выключен.');
    goalRevision++;
    if (running && !runInvalidated) void stop();
    update();
};
$('goal').onkeydown = e => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); $('compose').requestSubmit(); }
};
document.addEventListener('keydown',e => { if (e.key === 'Escape' && !e.isComposing) stop(); });
$('stop').onclick = stop;
$('scene').onchange = selectScene;
$('previewEnabled').onchange = () => {
    if (!$('previewEnabled').checked) invalidatePreview();
    update();
};
$('previewFps').value = normalizePreviewFps(readSetting('sky.previewFps'));
$('previewFps').onchange = () => writeSetting('sky.previewFps',normalizePreviewFps($('previewFps').value));
$('askBeforeSend').checked = readSetting('sky.confirmation') === 'ask';
$('askBeforeSend').onchange = () => {
    writeSetting('sky.confirmation',$('askBeforeSend').checked ? 'ask' : 'auto');
    settingsChanged();
};
$('engine').value = readSetting('sky.engine') || 'direct';
$('engine').onchange = () => { clearTask(); writeSetting('sky.engine',$('engine').value); update(); };
$('hwnd').onchange = () => { clearTask(); update(); };
$('model').onchange = () => { clearTask(); writeSetting('sky.model.'+$('provider').value,$('model').value); update(); };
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
