const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, 'skydrive.js'), 'utf8');
const html = fs.readFileSync(path.join(__dirname, 'skydrive.html'), 'utf8');
const report = {ok:true, scene:'point', total_ms:1, llm_ms:0, steps:[], calls:[]};
const settle = () => new Promise(resolve => setImmediate(resolve));

class Element {
    constructor() {
        this.children = [];
        this.attributes = {};
        this.parentElement = {hidden:false};
        this.style = {};
        this.value = '';
        this.textContent = '';
    }
    get selectedOptions() { return [{textContent:this.value}]; }
    add(option) { this.children.push(option); if (!this.value) this.value = String(option.value); }
    replaceChildren(...children) { this.children = []; this.append(...children); }
    append(...children) {
        this.children.push(...children);
        for (const child of children) child.parentElement = this;
    }
    remove() { this.parentElement.children = this.parentElement.children.filter(child => child !== this); }
    prepend(child) { this.children.unshift(child); child.parentElement = this; }
    setAttribute(name, value) { this.attributes[name] = value; }
    getAttribute(name) { return this.attributes[name] ?? null; }
    removeAttribute(name) { delete this.attributes[name]; }
    focus() {}
}

async function setup({
    allow = true, supported = true, startError = false, models = ['test'], onRun = () => report,
    storage = {getItem:() => null, setItem() {}}, cryptoApi, onProgress = () => ({events:[],state:'running'}),
    localSpeech = false, onStop = () => ({ok:true}), onDiscard = () => ({ok:true}), tabrinSpeech = false,
    onAvailability = () => ({available:false}), clock = performance, onUpload, onFileTarget,
} = {}) {
    const elements = Object.fromEntries([...html.matchAll(/\bid="([^"]+)"/g)].map(([,id]) => [id, new Element()]));
    for (const [,id,options] of html.matchAll(/<select id="([^"]+)"[^>]*>(.*?)<\/select>/gs)) {
        const first = options.match(/<option value="([^"]+)"/);
        const selected = options.match(/<option value="([^"]+)" selected>/);
        if (first) elements[id].value = (selected || first)[1];
    }
    elements.goal.maxLength = 800;
    elements.previewEnabled.checked = false;
    elements.voiceLocal.checked = false;
    const calls = [], sessions = [], documentEvents = {}, windowEvents = {}, prompts = [], headers = [], probes = [];
    const timers = new Map(), pollDelays = [];
    let nextTimer = 0;
    async function tick() {
        const scheduled = [...timers];
        for (const [id, callback] of scheduled) {
            timers.delete(id);
            callback();
        }
        await settle();
    }
    const descendants = node => [node, ...node.children.flatMap(descendants)];
    const approvals = () => descendants(elements.chat).filter(el => el.className?.split(' ').includes('approval'));
    class Speech {
        constructor() { sessions.push(this); this.aborted = 0; this.stopped = 0; this.backend = 'browser'; }
        start() { if (startError) throw new Error('device'); }
        abort() { this.aborted++; }
        stop() { this.stopped++; }
        result(text, isFinal, meta = {}) { this.onresult({results:[Object.assign([{transcript:text}],{isFinal})],...meta}); }
    }
    if (localSpeech) Speech.prototype.processLocally = false;
    class TabrinSpeech extends Speech {
        constructor() { super(); this.backend = 'tabrin'; }
    }
    vm.runInNewContext(source, {
        document:{
            getElementById:id => elements[id],
            querySelectorAll:selector => selector === '.approval' ? approvals() : [],
            createElement:() => new Element(),
            addEventListener:(name, fn) => { documentEvents[name] = fn; },
        },
        window:{
            SpeechRecognition:supported ? Speech : undefined,
            TabrinLocalSpeech:tabrinSpeech ? TabrinSpeech : undefined,
            addEventListener:(name, fn) => { windowEvents[name] = fn; },
        },
        confirm:prompt => { prompts.push(prompt); return allow; },
        crypto:cryptoApi,
        AbortController,
        setTimeout:(callback,ms) => {
            pollDelays.push(ms);
            timers.set(++nextTimer,callback);
            return nextTimer;
        },
        clearTimeout:id => timers.delete(id),
        get localStorage() {
            if (storage === null) throw new Error('Storage unavailable');
            return storage;
        },
        Option:class {constructor(text, value) { Object.assign(this,{text,value}); }},
        fetch:async (url, opts) => {
            if (url === '/api/skydrive/speech') {
                probes.push(opts);
                const availability = await onAvailability();
                return {ok:true,json:async () => availability};
            }
            if (url.startsWith('/api/skydrive/models')) return {ok:true, json:async () => ({models})};
            assert.equal(opts.headers['X-Tabrin-Panel'], 'desktop');
            const action = url.split('/').pop();
            if (url === '/api/desktop/windows') return {ok:true, json:async () => [{app:'test',title:'synthetic',hwnd:42}]};
            if (url.startsWith('/api/files/uploads?name=')) return {ok:true,json:async () => onUpload(url, opts.body, opts.signal)};
            if (action === 'file-target') return {ok:true,json:async () => onFileTarget(JSON.parse(opts.body),opts.signal)};
            const body = JSON.parse(opts.body);
            calls.push([action,body]);
            headers.push(opts.headers);
            if (action === 'progress') {
                const data = await onProgress(body,opts.signal);
                return {ok:!(data?.status >= 400),json:async () => data};
            }
            if (action === 'stop') return {ok:true, json:async () => onStop()};
            if (action === 'discard') return {ok:true, json:async () => onDiscard(body)};
            return {ok:true, json:async () => action === 'run' ? onRun(body) : {ok:true}};
        },
        performance:clock, setInterval, clearInterval,
    });
    await settle();
    const mic = () => { elements.voice.onclick(); return sessions.at(-1); };
    const mode = value => { elements.voiceMode.value = value; elements.voiceMode.onchange(); };
    const type = value => { elements.goal.value = value; elements.goal.oninput(); };
    const send = () => elements.compose.onsubmit({preventDefault() {}});
    const escape = () => documentEvents.keydown({key:'Escape'});
    const scene = async value => {
        elements.scene.value = value;
        elements.scene.onchange();
        await settle();
        if (value === 'window') elements.hwnd.value = '42';
    };
    return {elements,calls,headers,sessions,prompts,approvals,mic,mode,type,send,escape,windowEvents,scene,tick,pollDelays,probes};
}

async function filePanel(overrides={}) {
    const uploads = [];
    const panel = await setup({
        cryptoApi:{subtle:require('node:crypto').webcrypto.subtle},
        onUpload(url, file) {
            assert.equal(url,'/api/files/uploads?name='+encodeURIComponent(file.name));
            uploads.push(file);
            return {name:file.name,id:'a'.repeat(24),bytes:file.size};
        },
        onFileTarget(target) {
            assert.equal(target.hwnd,42);
            return {key:'b'.repeat(64)};
        },
        ...overrides
    });
    await panel.scene('window');
    const e = panel.elements;
    e.engine.value = 'dexter';
    e.engine.onchange();
    assert.equal(e.fileSettings.hidden,false);
    e.formFile.files = [{name:'Акт 1.txt',size:3,arrayBuffer:async () => Uint8Array.from([97,98,99]).buffer}];
    e.formFile.onchange();
    panel.type('Приложи Акт 1.txt');
    await settle();
    return {...panel,uploads};
}

test('one upload binds an opaque id, SHA and target to a single task', async () => {
    const panel = await filePanel();
    await panel.send();
    assert.equal(panel.uploads.length,1);
    const task = panel.calls.find(([key]) => key === 'run')[1];
    assert.equal(task.file_id,'a'.repeat(24));
    assert.equal(task.file_target,'b'.repeat(64));
    assert.equal(task.file_sha256,require('node:crypto').createHash('sha256').update('abc').digest('hex'));
    assert.equal(panel.elements.removeFile.hidden,true);
    panel.type('Новая задача');
    await panel.send();
    assert.equal(panel.calls.at(-1)[1].file_id,undefined);
    assert.equal(panel.uploads.length,1);
});

test('change of window, removal and direct mode drop file access', async () => {
    for (const action of ['hwnd','removeFile','engine','newTask']) {
        const panel = await filePanel();
        const e = panel.elements;
        if (action === 'engine') e.engine.value = 'direct';
        if (['removeFile','newTask'].includes(action)) e[action].onclick();
        else e[action].onchange();
        await panel.send();
        assert.equal(panel.uploads.length,0);
        assert.equal(e.removeFile.hidden,true);
        assert.equal(panel.calls.at(-1)[1].file_id,undefined);
    }
});

test('unavailable target or absent filename never uploads or runs', async () => {
    for (const missing of [true,false]) {
        const panel = await filePanel(missing ? {} : {onFileTarget:() => ({})});
        if (missing) panel.type('Приложи Акт 2.txt');
        await panel.send();
        assert.equal(panel.uploads.length,0);
        assert.equal(panel.calls.length,0);
    }
});

test('cancel during upload never posts run or stops an unrelated session', async () => {
    let release, started;
    const uploaded = new Promise(resolve => { release = resolve; });
    const pending = new Promise(resolve => { started = resolve; });
    const panel = await filePanel({onUpload:(_url,_body,signal) => { started(signal); return uploaded; }});
    const run = panel.send();
    const signal = await pending;
    await panel.elements.stop.onclick();
    await run;
    assert.equal(signal.aborted,true);
    release({name:'Акт 1.txt',bytes:3,id:'a'.repeat(24)});
    await settle();
    assert.equal(panel.calls.length,0);
    assert.equal(panel.elements.state.textContent,'Отменено');
});

test('escape closes the pending target check before its response', async () => {
    let signal;
    const panel = await filePanel({onFileTarget:(_body,request) => {
        signal = request;
        return new Promise(() => {});
    }});
    const run = panel.send();
    panel.escape();
    await run;
    assert.equal(signal.aborted,true);
    assert.equal(panel.elements.state.textContent,'Отменено');
    assert.equal(panel.calls.length,0);
});

test('default dictation writes into the field without sending a task', async () => {
    const panel = await setup();
    assert.equal(panel.elements.voiceMode.value,'dictation');
    assert.equal(panel.sessions.length,0);
    const speech = panel.mic();
    assert.match(panel.prompts[0],/службе распознавания/);
    assert.equal(speech.lang,'ru-RU');
    assert.equal(speech.interimResults,false);
    speech.result('стоп',true);
    assert.equal(panel.elements.goal.value,'стоп');
    assert.equal(panel.elements.voice.attributes['aria-pressed'],'false');
    assert.deepEqual(panel.calls,[]);
});

test('interim speech can revise its text and a duplicate final result cannot send again', async () => {
    const panel = await setup();
    panel.mode('command');
    panel.type('Текстовый черновик');
    const speech = panel.mic();
    assert.equal(speech.interimResults,true);
    speech.result('второй',false);
    assert.equal(panel.elements.voicePreview.textContent,'второй');
    speech.result('второй, нет, первый',false);
    assert.equal(panel.elements.voicePreview.textContent,'второй, нет, первый');
    assert.deepEqual(panel.calls,[]);
    speech.result('первый',true);
    speech.result('первый',true);
    speech.onend();
    await settle();
    assert.equal(panel.calls.length,1);
    assert.equal(panel.calls[0][0],'run');
    assert.equal(panel.calls[0][1].goal,'первый');
    assert.equal(panel.elements.goal.value,'Текстовый черновик');
    assert.equal(panel.elements.voicePreview.textContent,'');
    assert.equal(speech.aborted,1);
});

test('editing the interim text or typing closes the session and leaves manual submit available', async () => {
    const panel = await setup();
    panel.mode('command');
    const speech = panel.mic();
    speech.result('открой окно',false);
    panel.elements.voiceEdit.onclick();
    assert.equal(panel.elements.goal.value,'открой окно');
    speech.result('открой окно',true);
    const next = panel.mic();
    panel.type('Покажи окно');
    next.result('Открой окно',true);
    assert.deepEqual(panel.calls,[]);
    await panel.send();
    assert.equal(panel.calls[0][1].goal,'Покажи окно');
});

test('late callbacks cannot cross microphone sessions or survive a page close', async () => {
    const panel = await setup();
    panel.mode('command');
    const old = panel.mic();
    old.result('черновик',false);
    panel.mic();
    const next = panel.mic();
    old.result('открой окно',true);
    old.onerror();
    old.onend();
    assert.equal(panel.elements.voice.attributes['aria-pressed'],'true');
    assert.equal(panel.elements.voicePreview.textContent,'');
    panel.windowEvents.pagehide();
    next.result('стоп',true);
    assert.equal(next.aborted,1);
    assert.equal(panel.elements.voice.attributes['aria-pressed'],'false');
    assert.deepEqual(panel.calls,[]);
});

test('denial, missing Web Speech, startup errors and device loss leave the keyboard available', async () => {
    for (const options of [{allow:false},{supported:false},{startError:true},{}]) {
        const panel = await setup(options);
        panel.mode('command');
        const speech = panel.mic();
        if (speech && !options.startError) speech.onerror();
        speech?.result('поздняя команда',true);
        assert.equal(panel.elements.voice.attributes['aria-pressed'] ?? 'false','false');
        assert.deepEqual(panel.calls,[]);
        panel.type('Команда с клавиатуры');
        await panel.send();
        assert.equal(panel.calls[0][1].goal,'Команда с клавиатуры');
    }
});

const review = {...report, scene:'review', review:{token:'review-token', action:'click', target:'test', label:'test'}};
const question = {...report, ok:false, clarify:true, reply_to:'question-token', selected_app:'test', choices:[{name:'option'}]};

for (const [name, result, token] of [['review',review,'review-token'],['question',question,'question-token']]) {
    for (const trigger of ['Escape','speech']) {
        test(`${trigger} discards a pending ${name} once and disables stale callbacks`, async () => {
            const panel = await setup({onRun:() => result});
            panel.mode('command');
            panel.type('Покажи окно');
            await panel.send();
            const staleButton = panel.approvals()[0].children[0];
            if (trigger === 'Escape') panel.escape();
            else panel.mic().result('СТОП!',true);
            panel.escape();
            staleButton.onclick();
            await settle();
            assert.deepEqual(panel.calls.map(([action]) => action),['run','discard']);
            assert.deepEqual(panel.calls[1][1],{token});
            assert.equal(panel.approvals().length,0);
        });
    }
}

test('spoken stop uses the stop route during a run and revokes a late approval', async () => {
    let finish;
    const panel = await setup({onRun:() => new Promise(resolve => { finish = resolve; })});
    panel.mode('command');
    panel.mic().result('Покажи окно',true);
    await settle();
    const interrupt = panel.mic();
    interrupt.result('стоп',false);
    assert.deepEqual(panel.calls.map(([action]) => action),['run']);
    interrupt.result('стоп',true);
    interrupt.result('стоп',true);
    finish(review);
    await settle();
    assert.deepEqual(panel.calls.map(([action]) => action),['run','stop','discard']);
    assert.equal(panel.approvals().length,0);
});

test('a session armed during a run cannot submit a command after the run ends', async () => {
    let finish;
    const panel = await setup({onRun:() => new Promise(resolve => { finish = resolve; })});
    panel.mode('command');
    panel.type('Покажи окно');
    const running = panel.send();
    await settle();
    const interrupt = panel.mic();
    finish(report);
    await running;
    interrupt.result('открой окно',true);
    assert.equal(panel.elements.goal.value,'открой окно');
    panel.mic().result('стоп',true);
    await settle();
    assert.deepEqual(panel.calls.map(([action]) => action),['run']);
});

test('switching voice mode or planning ends the active speech session', async () => {
    const panel = await setup();
    panel.mode('command');
    const beforePlanning = panel.mic();
    panel.elements.planning.onchange();
    beforePlanning.result('Покажи окно',true);
    const beforeDictation = panel.mic();
    panel.mode('dictation');
    beforeDictation.result('Покажи окно',true);
    assert.deepEqual(panel.calls,[]);
    assert.equal(beforePlanning.aborted,1);
    assert.equal(beforeDictation.aborted,1);
});

test('manual confirmation sends its token once and closes unused speech input', async () => {
    const panel = await setup({onRun:body => body.token ? report : review});
    panel.mode('command');
    panel.type('Покажи окно');
    await panel.send();
    const speech = panel.mic();
    const confirmButton = panel.approvals()[0].children[0];
    confirmButton.onclick();
    confirmButton.onclick();
    speech.result('стоп',true);
    await settle();
    assert.deepEqual(panel.calls.map(([action]) => action),['run','run']);
    assert.deepEqual(panel.calls[1][1],{token:'review-token',approve:true});
    assert.equal(speech.aborted,1);
});


test('mouse mode defaults to gestures and follows the selected engine, scene and Canvas surface', async () => {
    const panel = await setup();
    const {elements} = panel;
    assert.equal(elements.pointer.value,'gesture');
    for (const scene of ['auto','window','buttons','canvas']) {
        await panel.scene(scene);
        assert.equal(elements.pointer.parentElement.hidden,false);
        panel.type('Обычная команда');
        await panel.send();
        const body = panel.calls.at(-1)[1];
        assert.equal(body.pointer,'gesture');
        assert.equal(body.model,'test');
        assert.equal(body.goal,'Обычная команда');
        assert.equal(body.stream_fps, ['auto','window'].includes(scene) ? 0 : undefined);
        assert.match(elements.pointerHelp.textContent,/10 кадров\/с/);
    }

    elements.pointer.value = 'locate';
    elements.pointer.onchange();
    panel.type('Одиночный клик');
    await panel.send();
    assert.equal(panel.calls.at(-1)[1].pointer,'locate');

    elements.surface.value = 'browser';
    elements.surface.onchange();
    assert.equal(elements.pointer.parentElement.hidden,false);
    assert.equal(elements.pointer.value,'locate');
    panel.type('Вкладка стенда');
    await panel.send();
    assert.equal(panel.calls.at(-1)[1].surface,'browser');
    assert.equal(Object.hasOwn(panel.calls.at(-1)[1],'pointer'),false);

    for (const scene of ['browser','stream','auto','window','buttons']) {
        await panel.scene(scene);
        if (['auto','window','buttons'].includes(scene)) {
            elements.engine.value = 'dexter';
            elements.engine.onchange();
        }
        assert.equal(elements.pointer.parentElement.hidden,true);
        panel.type('Команда');
        await panel.send();
        assert.equal(Object.hasOwn(panel.calls.at(-1)[1],'pointer'),false);
    }
});

test('gesture benchmarks use their English examples and fixed settings without an available model', async () => {
    const panel = await setup({models:[]});
    const {elements} = panel;
    elements.planning.value = 'stream';
    await panel.scene('canvas');
    elements.pointer.value = 'locate';
    elements.pointer.onchange();
    elements.surface.value = 'browser';
    elements.surface.onchange();
    elements.stream_fps.value = '15';
    const examples = {
        slider:'Drag the green slider handle horizontally to the orange target and release it',
        path:'Drag the green dot along the path to the orange circle',
    };
    for (const [scene,goal] of Object.entries(examples)) {
        await panel.scene(scene);
        assert.match(html,new RegExp('data-scene="'+scene+'"'));
        assert.equal(elements.goal.value,goal);
        assert.equal(elements.engine.value,'direct');
        assert.equal(elements.planning.disabled,true);
        assert.equal(elements.pointer.disabled,true);
        assert.equal(elements.canvasSource.hidden,true);
        assert.equal(elements.modelSettings.hidden,true);
        assert.equal(elements.send.disabled,false);
        await panel.send();
        assert.deepEqual(panel.calls.at(-1),['run',{scene,goal,engine:'direct',mode:'batch',planning:'batch',pointer:'gesture',surface:'windows'}]);
    }
    await panel.scene('canvas');
    assert.equal(elements.surface.value,'browser');
    assert.equal(elements.pointer.value,'locate');
    assert.equal(elements.planning.value,'stream');
});

test('gesture reports render the step label, telemetry, verification, scene and pointer mode', async () => {
    const panel = await setup({
        onRun:body => ({
            ...report,
            scene: body.scene === 'auto' ? 'point' : body.scene,
            model:'default',
            engine:'direct',
            pointer:'gesture',
            field:{exits:0},
            steps:[
                {action:'gesture',source:'dexter_gesture',label:'Example drag',ms:205,prediction_ms:83.4,presses:1,scroll_ticks:-2,verified:true},
                {action:'gesture',source:'dexter_gesture',label:'Another drag',ms:20,presses:0,scroll_ticks:0,verified:false},
            ],
        }),
    });
    const scenes = {auto:'Действия мышью выполнены',slider:'Ползунок',path:'Дорожка'};
    for (const [scene,result] of Object.entries(scenes)) {
        await panel.scene(scene);
        if (scene === 'auto') panel.type('Синтетический жест');
        await panel.send();
        const [title,row,unverified,summary] = panel.elements.chat.children.at(-1).children;
        assert.match(title.textContent,new RegExp(result));
        assert.match(row.textContent,/Жест · Example drag/);
        assert.match(row.children[0].textContent,/Жесты Dexter 83 мс · Нажатия 1 · Шаги прокрутки -2 · ✓ 205 мс/);
        assert.match(unverified.children[0].textContent,/Нажатия 0 · Шаги прокрутки 0 · Без подтверждения/);
        assert.match(summary.textContent,/Жесты Dexter/);
        assert.doesNotMatch(summary.textContent,/undefined/);
    }
});


const movingGoal = count => 'Нажми движущиеся зелёные кнопки от 1 до '+count+' по порядку, каждую один раз';

test('moving and static buttons appear in that order in both groups of shortcuts', () => {
    for (const id of ['examples','benchExamples']) {
        const group = html.match(new RegExp('<div[^>]*id="'+id+'">([\\s\\S]*?)</div>'))[1];
        const firstScenes = [...group.matchAll(/data-scene="([^"]+)">([^<]+)<\/button>/g)].slice(0,2);
        assert.deepEqual(firstScenes.map(([,scene,label]) => [scene,label]),[
            ['moving','Движущиеся кнопки'],['buttons','Статичные кнопки'],
        ]);
    }
});

test('moving requires a planner model and selects Windows gestures or browser clicks', async () => {
    const panel = await setup();
    const {elements} = panel;
    await panel.scene('canvas');
    elements.surface.value = 'browser';
    elements.surface.onchange();
    elements.pointer.value = 'locate';
    elements.pointer.onchange();

    await panel.scene('moving');
    assert.equal(elements.goal.value,movingGoal(8));
    assert.equal(elements.surface.value,'windows');
    assert.equal(elements.pointer.value,'gesture');
    assert.equal(elements.canvasSource.hidden,false);
    assert.equal(elements.engine.disabled,true);
    assert.equal(elements.pointer.parentElement.hidden,false);
    assert.equal(elements.modelSettings.hidden,false);
    await panel.send();
    assert.deepEqual(panel.calls.at(-1),['run',{
        provider:'dream',model:'test',scene:'moving',mode:'batch',engine:'direct',goal:movingGoal(8),
        planning:'batch',surface:'windows',pointer:'gesture',target_count:8,target_radius:36,stream_fps:0,
    }]);

    elements.surface.value = 'browser';
    elements.surface.onchange();
    assert.equal(elements.pointer.parentElement.hidden,false);
    assert.equal(elements.pointer.value,'locate');
    elements.target_radius.value = '66';
    elements.planning.value = 'stream';
    elements.planning.onchange();
    panel.type(movingGoal(8));
    await panel.send();
    assert.deepEqual(panel.calls.at(-1),['run',{
        provider:'dream',model:'test',scene:'moving',mode:'batch',engine:'direct',goal:movingGoal(8),
        planning:'stream',surface:'browser',target_count:8,target_radius:66,
    }]);

    const offline = await setup({models:[]});
    await offline.scene('moving');
    await offline.send();
    assert.deepEqual(offline.calls,[]);
});

test('a failed moving run shows recorded hits, misses, diameter and distances', async () => {
    const panel = await setup({onRun:() => ({
        ...report, scene:'moving', ok:false, error:'Стенд не подтвердил результат',
        field:{
            order:[1,2], target_count:12, misses:1, diameter_px:18,
            attempts:[{expected:1,button:1,distance_px:0},{expected:2,button:2,distance_px:4.2},{expected:3,button:4,distance_px:51.7}],
        },
    })});
    await panel.scene('moving');
    await panel.send();
    const lines = panel.elements.chat.children.at(-1).children.map(child => child.textContent);
    assert.equal(lines[0],'Стенд не подтвердил результат');
    assert.match(lines[1],/Попадания 2 из 12 · Порядок попаданий 1 → 2 · Промахи 1 · Диаметр 18 px/);
    assert.match(lines[2],/цель 1 · нажата 1 · до центра цели 0 px/);
    assert.match(lines[3],/цель 2 · нажата 2 · до центра цели 4,2 px/);
    assert.match(lines[4],/цель 3 · нажата 4 · до центра цели 51,7 px/);
});

test('moving can report a first-attempt miss with an empty hit order', async () => {
    const panel = await setup({onRun:() => ({
        ...report, scene:'moving', ok:false, field:{
            order:[], target_count:8, misses:1, diameter_px:18, attempts:[{expected:1,button:null,distance_px:23}],
        },
    })});
    await panel.scene('moving');
    await panel.send();
    const [title,summary,attempt] = panel.elements.chat.children.at(-1).children;
    assert.equal(title.textContent,'Серия не пройдена');
    assert.match(summary.textContent,/Попадания 0 из 8 · Порядок попаданий — · Промахи 1/);
    assert.match(attempt.textContent,/цель 1 · мимо · до центра цели 23 px/);
});


test('target count updates only the moving example and is sent only for moving', async () => {
    const panel = await setup();
    const {elements} = panel;
    const targetCount = elements.target_count;
    const options = html.match(/<select id="target_count">(.*?)<\/select>/)[1];
    assert.deepEqual([...options.matchAll(/value="(\d+)"/g)].map(([,value]) => Number(value)),[4,6,8,12]);
    assert.equal(targetCount.value,'8');
    assert.equal(targetCount.parentElement.hidden,true);
    assert.equal(targetCount.disabled,true);

    await panel.scene('moving');
    assert.equal(targetCount.parentElement.hidden,false);
    assert.equal(targetCount.disabled,false);
    for (const count of [4,6,8,12]) {
        targetCount.value = String(count);
        targetCount.onchange();
        assert.equal(elements.goal.value,movingGoal(count));
        await panel.send();
        const body = panel.calls.at(-1)[1];
        assert.equal(body.target_count,count);
        assert.equal(body.goal,movingGoal(count));
        panel.type(movingGoal(count));
    }

    panel.type('Нажми только первую движущуюся кнопку');
    targetCount.value = '6';
    targetCount.onchange();
    assert.equal(elements.goal.value,'Нажми только первую движущуюся кнопку');
    await panel.send();
    assert.equal(panel.calls.at(-1)[1].target_count,6);
    assert.equal(panel.calls.at(-1)[1].goal,'Нажми только первую движущуюся кнопку');

    await panel.scene('canvas');
    assert.equal(targetCount.parentElement.hidden,true);
    assert.equal(targetCount.disabled,true);
    await panel.send();
    assert.equal(Object.hasOwn(panel.calls.at(-1)[1],'target_count'),false);
    assert.equal(Object.hasOwn(panel.calls.at(-1)[1],'target_radius'),false);
    await panel.scene('moving');
    assert.equal(elements.goal.value,movingGoal(6));
});


test('a completed moving series with misses shows measured first and remaining results without a retry warning', async () => {
    const panel = await setup({onRun:() => ({
        ...report, scene:'moving', pointer:'gesture', ok:false, completed:true,
        input_sent:true, verified:false, error:'Не все цели достигнуты',
        steps:[120,10,35,45].map((ms,index) => ({
            action:'gesture',ms,verified:index % 2 === 1,press_frame_number:[11,undefined,0,9][index],
        })),
        field:{
            target_count:4, diameter_px:18, misses:2, order:[2,4],
            attempts:[
                {expected:1,button:2,distance_px:25},
                {expected:2,button:2,distance_px:0},
                {expected:3,button:null},
                {expected:4,button:4,distance_px:5},
            ],
        },
    })});
    await panel.scene('moving');
    await panel.send();
    const lines = panel.elements.chat.children.at(-1).children.map(child => child.textContent);
    assert.equal(panel.elements.state.textContent,'Серия завершена · 2 из 4');
    assert.equal(lines[0],'Серия завершена · 2 из 4');
    assert.match(lines[5],/Попадания 2 из 4 · Порядок попаданий 2 → 4 · Промахи 2/);
    assert.equal(lines[6],'Первая цель · 120 мс · промах, нажата 2 вместо 1');
    assert.equal(lines[7],'Остальные цели · 2/3 · среднее время жеста 30 мс');
    const steps = panel.elements.chat.children.at(-1).children.slice(1,5);
    assert.deepEqual(steps.map(step => step.children[0].textContent),[
        'Промах · 120 мс','✓ 10 мс','Промах · 35 мс','✓ 45 мс',
    ]);
    assert.equal(lines.slice(8).length,4);
    assert.match(lines[8],/^Попытка 1 .* Кадр нажатия Dexter №11$/);
    assert.doesNotMatch(lines[9],/Dexter/);
    assert.equal(lines[10],'Попытка 3 · цель 3 · мимо');
    assert.equal(lines[11],'Попытка 4 · цель 4 · нажата 4 · до центра цели 5 px · Кадр нажатия Dexter №9');
    assert.doesNotMatch(lines.join(' '),/Не повторяйте/);
});

test('a completed moving series excludes the successful first click from the remaining hit count', async () => {
    const panel = await setup({onRun:() => ({
        ...report, scene:'moving', pointer:'locate', ok:true, completed:true,
        steps:[99,15,20,25].map(ms => ({action:'click',ms})),
        field:{
            target_count:4, misses:0, order:[1,2,3,4],
            attempts:[1,2,3,4].map(number => ({expected:number,button:number})),
        },
    })});
    await panel.scene('moving');
    await panel.send();
    const lines = panel.elements.chat.children.at(-1).children.map(child => child.textContent);
    assert.equal(lines[0],'Серия завершена · 4 из 4');
    assert.ok(lines.includes('Первая цель · 99 мс · попадание'));
    assert.ok(lines.includes('Остальные цели · 3/3 · среднее время клика 20 мс'));
    assert.equal(lines.filter(line => line.startsWith('Попытка')).length,4);
});

test('an unfinished moving series retains the stopped status and warning for uncertain input', async () => {
    const panel = await setup({onRun:() => ({
        ...report, scene:'moving', ok:false, completed:false, input_sent:true, error:'Серия прервана',
        steps:[{action:'gesture',ms:30,verified:false}],
        field:{target_count:4, misses:0, order:[1], attempts:[{expected:1,button:1}]},
    })});
    await panel.scene('moving');
    await panel.send();
    const lines = panel.elements.chat.children.at(-1).children.map(child => child.textContent);
    assert.equal(panel.elements.state.textContent,'Остановлено');
    assert.equal(lines[0],'Серия прервана');
    const step = panel.elements.chat.children.at(-1).children[1];
    assert.equal(step.children[0].textContent,'Без подтверждения · 30 мс');
    assert.match(lines.join(' '),/Попадания 1 из 4.*Ввод уже отправлен. Не повторяйте/);
});


test('a replaced moving field never inherits press frames from unconfirmed gesture steps', async () => {
    const attempts = [
        {expected:1,button:1,distance_px:0},
        {expected:2,button:null,distance_px:20},
    ];
    for (const [fieldAttempts,completed] of [[attempts.slice(0,1),false],[attempts,undefined]]) {
        const panel = await setup({onRun:() => ({
            ...report,scene:'moving',pointer:'gesture',ok:false,completed,input_sent:true,
            error:'Поле перезапущено или количество кнопок изменилось',
            steps:[
                {action:'gesture',ms:30,verified:true,press_frame_number:11},
                {action:'gesture',ms:35,verified:false,press_frame_number:9},
            ],
            field:{run_id:'replacement',target_count:4,order:[1],misses:fieldAttempts.length-1,attempts:fieldAttempts},
        })});
        await panel.scene('moving');
        await panel.send();
        const lines = panel.elements.chat.children.at(-1).children.map(child => child.textContent);
        assert.equal(panel.elements.state.textContent,'Остановлено');
        assert.equal(lines[0],'Поле перезапущено или количество кнопок изменилось');
        assert.equal(lines.filter(line => line.startsWith('Попытка')).length,fieldAttempts.length);
        assert.ok(lines.includes('Попытка 1 · цель 1 · нажата 1 · до центра цели 0 px'));
        assert.doesNotMatch(lines.join(' '),/Кадр нажатия Dexter/);
    }
});

test('moving FPS is a gesture ceiling and leaves custom goals untouched', async () => {
    const panel = await setup();
    await panel.scene('moving');
    const {elements} = panel;
    const fps = elements.stream_fps;
    const goal = 'Нажми только первые две цели';
    panel.type(goal);
    assert.equal(fps.parentElement.hidden,false);
    assert.equal(elements.defaultFps.textContent,'По умолчанию · 10 кадров/с');
    assert.match(elements.visualRateHint.textContent,/Потолок/);
    const options = html.match(/<select id="stream_fps"[^>]*>(.*?)<\/select>/)[1];
    assert.deepEqual([...options.matchAll(/value="(\d+)"/g)].map(([,value]) => Number(value)),[0,5,10,15]);

    for (const limit of [5,10,15,0]) {
        fps.value = String(limit);
        fps.onchange();
        assert.equal(elements.goal.value,goal);
        await panel.send();
        const body = panel.calls.at(-1)[1];
        assert.equal(body.stream_fps,limit);
        assert.equal(body.goal,goal);
        panel.type(goal);
    }

    fps.value = '15';
    elements.pointer.value = 'locate';
    elements.pointer.onchange();
    assert.equal(fps.parentElement.hidden,true);
    assert.equal(fps.disabled,true);
    await panel.send();
    assert.equal(panel.calls.at(-1)[1].pointer,'locate');
    assert.equal(Object.hasOwn(panel.calls.at(-1)[1],'stream_fps'),false);

    panel.type(goal);
    elements.pointer.value = 'gesture';
    elements.pointer.onchange();
    elements.surface.value = 'browser';
    elements.surface.onchange();
    assert.equal(fps.parentElement.hidden,true);
    await panel.send();
    assert.equal(Object.hasOwn(panel.calls.at(-1)[1],'stream_fps'),false);
});

test('tab gestures are opt-in and mouse choices stay separate by scene and surface', async () => {
    const panel = await setup();
    const {elements} = panel;
    const goal = 'Нажми только первую цель';
    function surface(value) {
        elements.surface.value = value;
        elements.surface.onchange();
    }
    function pointer(value) {
        elements.pointer.value = value;
        elements.pointer.onchange();
    }
    async function send(expectedSurface, expectedPointer, expectedFps) {
        assert.equal(elements.goal.value,goal);
        await panel.send();
        const body = panel.calls.at(-1)[1];
        assert.equal(body.engine,'direct');
        assert.equal(body.surface,expectedSurface);
        assert.equal(body.goal,goal);
        assert.equal(Object.hasOwn(body,'pointer'),expectedPointer !== undefined);
        assert.equal(body.pointer,expectedPointer);
        assert.equal(Object.hasOwn(body,'stream_fps'),expectedFps !== undefined);
        assert.equal(body.stream_fps,expectedFps);
        panel.type(goal);
    }

    for (const scene of ['moving','canvas']) {
        await panel.scene(scene);
        panel.type(goal);
        assert.equal(elements.surface.value,'windows');
        assert.equal(elements.pointer.value,'gesture');
        if (scene === 'moving') {
            elements.stream_fps.value = '15';
            elements.stream_fps.onchange();
        }
        await send('windows','gesture',scene === 'moving' ? 15 : undefined);

        surface('browser');
        assert.equal(elements.pointer.parentElement.hidden,false);
        assert.equal(elements.pointer.value,'locate');
        assert.equal(elements.stream_fps.parentElement.hidden,true);
        await send('browser',undefined,undefined);

        pointer('gesture');
        assert.equal(elements.stream_fps.parentElement.hidden,scene === 'canvas');
        assert.equal(elements.stream_fps.disabled,scene === 'canvas');
        await send('browser','gesture',scene === 'moving' ? 0 : undefined);
        if (scene === 'moving') {
            elements.stream_fps.value = '5';
            elements.stream_fps.onchange();
            await send('browser','gesture',5);
        }

        surface('windows');
        assert.equal(elements.pointer.value,'gesture');
        await send('windows','gesture',scene === 'moving' ? 15 : undefined);
        pointer('locate');
        await send('windows','locate',undefined);
        surface('browser');
        assert.equal(elements.pointer.value,'gesture');
        await send('browser','gesture',scene === 'moving' ? 5 : undefined);
        surface('windows');
        assert.equal(elements.pointer.value,'locate');
        surface('browser');
        pointer('locate');
        assert.equal(elements.stream_fps.parentElement.hidden,true);
        await send('browser','locate',undefined);
        if (scene === 'moving') pointer('gesture');
    }

    await panel.scene('moving');
    assert.equal(elements.surface.value,'browser');
    assert.equal(elements.pointer.value,'gesture');
    assert.equal(elements.stream_fps.value,'5');
});

test('moving gesture report shows the submitted ceiling and averages only measured gestures', async () => {
    const panel = await setup({onRun:() => ({
        ...report, scene:'moving', pointer:'gesture', ok:false, completed:true,
        steps:[
            {action:'gesture',ms:20,stream_fps:8.2,stream_frames:3},
            {source:'dexter_gesture',ms:20,stream_fps:7.6},
            {action:'gesture',ms:20,stream_fps:0,stream_frames:1},
            {action:'click',ms:20,stream_fps:100},
        ],
        field:{target_count:4,order:[1,3],misses:2},
    })});
    await panel.scene('moving');
    await panel.send();
    let lines = panel.elements.chat.children.at(-1).children.map(child => child.textContent).join(' ');
    assert.match(lines,/Заданный потолок 10 кадров\/с · Замеры FPS 2 из 3 · Средняя фактическая частота 7,9 кадров\/с/);
    panel.elements.stream_fps.value = '15';
    await panel.send();
    lines = panel.elements.chat.children.at(-1).children.map(child => child.textContent).join(' ');
    assert.match(lines,/Заданный потолок 15 кадров\/с · Замеры FPS 2 из 3 · Средняя фактическая частота 7,9 кадров\/с/);
});


test('moving gesture report explains when there are no measurable frame intervals', async () => {
    const panel = await setup({onRun:() => ({
        ...report, scene:'moving', pointer:'gesture', ok:false, completed:true,
        steps:[
            {action:'gesture',ms:20,stream_fps:0,stream_frames:1},
            {action:'gesture',ms:20,stream_fps:0,stream_frames:2},
            {action:'gesture',ms:20,stream_fps:null},
            {action:'gesture',ms:20,stream_fps:9,stream_frames:1},
        ],
        field:{target_count:4,order:[2],misses:3},
    })});
    await panel.scene('moving');
    await panel.send();
    const lines = panel.elements.chat.children.at(-1).children.map(child => child.textContent).join(' ');
    assert.match(lines,/Замеры FPS 0 из 4 · Нет измеримых интервалов между кадрами/);
    assert.doesNotMatch(lines,/Средняя фактическая частота/);
});


const setConfirmation = (panel, checked) => {
    panel.elements.askBeforeSend.checked = checked;
    panel.elements.askBeforeSend.onchange();
};

test('confirmation defaults to automatic sending and saves explicit choices for new auto and window tasks', async () => {
    const saved = new Map();
    const storage = {getItem:key => saved.get(key), setItem:(key,value) => saved.set(key,value)};
    const panel = await setup({storage});
    const {elements} = panel;
    assert.equal(elements.askBeforeSend.checked,false);
    assert.equal(elements.confirmationSetting.hidden,false);
    assert.match(elements.confirmationHint.textContent,/отключено|выключено/);
    assert.match(elements.confirmationHint.textContent,/может уйти сразу.*«спроси».*поверх приложений.*замену черновика уточняем в панели/);
    const goal = 'Спроси перед отправкой сообщения';
    panel.type(goal);
    await panel.send();
    assert.equal(panel.calls.at(-1)[1].confirmation,'auto');
    assert.equal(panel.calls.at(-1)[1].goal,goal);

    setConfirmation(panel,true);
    assert.match(elements.confirmationHint.textContent,/спросит один раз.*поверх приложений/);
    const reopened = await setup({storage});
    assert.equal(reopened.elements.askBeforeSend.checked,true);
    await reopened.scene('window');
    assert.equal(reopened.elements.confirmationSetting.hidden,false);
    reopened.type('Отправь сообщение');
    await reopened.send();
    assert.equal(reopened.calls.at(-1)[1].confirmation,'ask');
    assert.equal(reopened.calls.at(-1)[1].hwnd,42);

    setConfirmation(reopened,false);
    await reopened.scene('buttons');
    assert.equal(reopened.elements.confirmationSetting.hidden,true);
    reopened.type('Нажми кнопки');
    await reopened.send();
    assert.equal(Object.hasOwn(reopened.calls.at(-1)[1],'confirmation'),false);
    assert.equal((await setup({storage})).elements.askBeforeSend.checked,false);
});

test('confirmation works for voice commands and cancellation with blocked storage', async () => {
    const panel = await setup({storage:null,onRun:() => ({cancelled:true})});
    assert.equal(panel.elements.askBeforeSend.checked,false);
    setConfirmation(panel,true);
    panel.mode('command');
    panel.type('Текстовый черновик');
    panel.mic().result('Отправь сообщение',true);
    await settle();
    assert.equal(panel.calls.at(-1)[1].confirmation,'ask');
    assert.equal(panel.elements.state.textContent,'Отменено');
    assert.equal(panel.elements.goal.value,'Текстовый черновик');
});

test('confirmation setting is hidden during clarification and omitted when resuming by token', async () => {
    const panel = await setup({onRun:body => body.token ? report : question});
    setConfirmation(panel,true);
    panel.type('Отправь сообщение');
    await panel.send();
    assert.equal(panel.elements.confirmationSetting.hidden,true);
    assert.equal(panel.elements.askBeforeSend.disabled,true);
    panel.type('Первый вариант');
    await panel.send();
    assert.deepEqual(panel.calls.at(-1)[1],{token:'question-token',answer:'Первый вариант'});
    assert.equal(panel.elements.confirmationSetting.hidden,false);
});

test('review discloses sending after fill and keeps the approval request token-only', async () => {
    const fillReview = {...review, review:{...review.review, action:'fill', label:'Поле', text:'Готово',
        replace:true, send_after_fill:true}};
    const panel = await setup({onRun:body => body.token ? report : fillReview});
    setConfirmation(panel,true);
    panel.type('Отправь ответ');
    await panel.send();
    const reply = panel.elements.chat.children.at(-1);
    assert.ok(reply.children.some(child => child.textContent === 'Заменить черновик «Поле» текстом «Готово» и отправить сообщение'));
    const button = panel.approvals()[0].children[0];
    assert.equal(button.textContent,'Ввести и отправить');
    button.onclick();
    await settle();
    assert.deepEqual(panel.calls.at(-1)[1],{token:'review-token',approve:true});
});


test('verified final effects show what was observed and old results retain their titles', async () => {
    const effects = [
        ['history',true,'Сообщение появилось в истории'],
        ['appeared',true,'Нужный элемент появился'],
        ['gone',true,'Элемент исчез'],
        ['history',false,'Агент завершил работу'],
        ['drawing',false,'Агент завершил работу'],
        [undefined,true,'Агент завершил работу'],
    ];
    for (const [effect,verified,title] of effects) {
        const panel = await setup({onRun:() => ({...report,scene:'agent',effect,verified})});
        panel.type('Выполни задачу');
        await panel.send();
        const reply = panel.elements.chat.children.at(-1);
        assert.equal(reply.children[0].textContent,title);
        assert.doesNotMatch(title,/достав/iu);
    }
});

test('drawing reports attribute tool navigation and the stroke to their actual executors', async () => {
    for (const [source,changed,label,details,summary] of [
        ['dexter',true,'Инструмент · Карандаш','Наведение Dexter 24 мс · ✓ 30 мс','Наведение на инструмент — Dexter'],
        ['uia',false,'Уже выбран · Карандаш','UIA · ✓ 30 мс','Проверка инструмента — UIA'],
    ]) {
        const panel = await setup({onRun:() => ({
            ...report,scene:'agent',engine:'direct',effect:'drawing',verified:true,
            steps:[
                {action:'tool',label:'Карандаш',source,changed,prediction_ms:24,verified:true,ms:30},
                {action:'draw',label:'Круг',source:'native_stroke',points:64,verified:true,ms:120},
            ],
        })});
        panel.type('Нарисуй круг');
        await panel.send();
        const reply = panel.elements.chat.children.at(-1);
        assert.equal(reply.children[0].textContent,'Рисунок проверен на холсте');
        assert.deepEqual(reply.children.slice(1,3).map(row => [row.textContent,row.children[0].textContent]),[
            [label,details],
            ['Рисование · Круг','Траектория Tabrin · точек 64 · ✓ 120 мс'],
        ]);
        assert.equal(reply.children.at(-1).textContent,summary+' · Траектория — Tabrin');
    }
});

test('a native drawing report omits the configured pointer mode', async () => {
    for (const pointer of ['gesture','locate']) {
        const panel = await setup({onRun:() => ({
            ...report,scene:'agent',engine:'direct',pointer,effect:'drawing',verified:true,
            steps:[{action:'draw',label:'Круг',source:'native_stroke',points:64,verified:true,ms:120}],
        })});
        panel.type('Нарисуй круг карандашом');
        await panel.send();
        const reply = panel.elements.chat.children.at(-1);
        assert.equal(reply.children.at(-1).textContent,'Траектория — Tabrin');
    }
});

test('unknown final effect warns against repeating without asking the user to verify', async () => {
    for (const [ok,input_sent] of [[true,false],[false,true]]) {
        const panel = await setup({onRun:() => ({...report,scene:'agent',ok,input_sent,effect:'unknown',verified:false})});
        panel.type('Выполни задачу');
        await panel.send();
        const reply = panel.elements.chat.children.at(-1);
        assert.equal(reply.children[0].textContent,'Результат не подтверждён');
        assert.equal(panel.elements.state.textContent,'Результат не подтверждён');
        assert.match(reply.children.at(-1).textContent,/Не повторяйте/);
        assert.doesNotMatch(reply.children.map(child => child.textContent).join(' '),/Проверьте|Выполнено/);
        assert.equal(panel.approvals().length,0);
    }
});

test('effect reporting preserves errors, stopped status and cancellation', async () => {
    const error = 'Не удалось завершить действие';
    const cases = [
        [{...report,ok:false,effect:'unknown',verified:false,error},'Остановлено',error],
        [{...report,ok:false,effect:'drawing',verified:false,error,
            steps:[{action:'draw',label:'Круг',source:'native_stroke'}]},'Остановлено',error],
        [{...report,effect:'drawing',verified:true,error},'Остановлено',error],
        [{...report,effect:'history',verified:true,error_code:'stopped'},'Остановлено','Остановлено'],
        [{...report,ok:false,effect:'unknown',verified:false,error_code:'stopped',error},'Остановлено',error],
        [{cancelled:true,effect:'unknown',verified:false},'Отменено','Действие отменено.'],
    ];
    for (const [response,state,title] of cases) {
        const panel = await setup({onRun:() => response});
        panel.type('Выполни задачу');
        await panel.send();
        const reply = panel.elements.chat.children.at(-1);
        assert.equal(panel.elements.state.textContent,state);
        assert.equal(reply.children[0]?.textContent ?? reply.textContent,title);
    }
});

test('effect metadata does not replace review or clarification prompts', async () => {
    const cases = [
        [{...review,effect:'history',verified:true},'Подтверждение','Подтвердите действие'],
        [{...question,effect:'unknown',verified:false},'Нужен выбор','Нужно уточнение'],
    ];
    for (const [response,state,title] of cases) {
        const panel = await setup({onRun:() => response});
        panel.type('Выполни задачу');
        await panel.send();
        const reply = panel.elements.chat.children.at(-1);
        assert.equal(panel.elements.state.textContent,state);
        assert.equal(reply.children[0].textContent,title);
        assert.equal(panel.approvals().length,1);
    }
});


function fakeCrypto() {
    let calls = 0;
    return {getRandomValues:bytes => {
        for (let index = 0; index < bytes.length; index++) bytes[index] = calls+index;
        calls += 16;
        return bytes;
    }};
}

test('live progress uses secure run keys only when crypto is available', async () => {
    const legacy = await setup();
    legacy.elements.previewEnabled.checked = true;
    legacy.type('Команда');
    await legacy.send();
    await legacy.tick();
    assert.equal(Object.hasOwn(legacy.headers[0],'X-Tabrin-Run'),false);
    assert.equal(Object.hasOwn(legacy.headers[0],'X-Tabrin-Preview'),false);
    assert.deepEqual(legacy.calls.map(([action]) => action),['run']);

    const panel = await setup({cryptoApi:fakeCrypto()});
    for (let index = 0; index < 2; index++) {
        panel.type('Команда');
        await panel.send();
    }
    const keys = panel.headers.map(header => header['X-Tabrin-Run']);
    assert.deepEqual(keys,['000102030405060708090a0b0c0d0e0f','101112131415161718191a1b1c1d1e1f']);
    assert.ok(panel.headers.every(header => !Object.hasOwn(header,'X-Tabrin-Preview')));
    assert.ok(panel.calls.every(([,body]) => !Object.hasOwn(body,'key')));
});

test('preview is opt-in and progress retries the same cursor without overlapping slow polls', async () => {
    let finish, unblock, polls = 0;
    const frame = {number:3,age_ms:32,jpeg:'YWJj'};
    const panel = await setup({
        cryptoApi:fakeCrypto(),
        onRun:() => new Promise(resolve => { finish = resolve; }),
        onProgress:() => {
            polls++;
            if (polls === 1) throw new Error('Temporary error');
            if (polls === 2) return new Promise(resolve => { unblock = resolve; });
            return {state:'running',events:[{seq:5,event:'prediction',attempt:1}],frame};
        },
    });
    panel.elements.previewEnabled.checked = true;
    panel.type('Команда');
    const running = panel.send();
    await settle();
    assert.equal(panel.headers[0]['X-Tabrin-Preview'],'1');
    assert.equal(panel.elements.previewEnabled.disabled,true);
    await panel.tick();
    await panel.tick();
    await panel.tick();
    assert.equal(polls,2);
    unblock({state:'running',events:[
        {seq:4,event:'first_step',attempt:1},
        {seq:2,event:'window_ready',attempt:1,selected_app:'Блокнот'},
        {seq:3,event:'fallback',attempt:1,reason:'Поток оборвался'},
    ],frame});
    await settle();
    assert.equal(panel.elements.runFrame.getAttribute('src'),'data:image/jpeg;base64,YWJj');
    assert.match(panel.elements.frameInfo.textContent,/Кадр №3 · возраст \d+ мс/);
    assert.match(panel.elements.chat.children.at(-1).textContent,/Блокнот[\s\S]*Поток оборвался/);
    await panel.tick();
    assert.deepEqual(panel.calls.filter(([action]) => action === 'progress').map(([,body]) => body.after),[0,0,4]);
    assert.ok(panel.headers.every(header => header['X-Tabrin-Run'] === panel.headers[0]['X-Tabrin-Run']));
    panel.escape();
    assert.equal(panel.elements.runFrame.getAttribute('src'),null);
    finish(report);
    await running;
    await panel.tick();
    assert.equal(polls,3);
    assert.equal(panel.elements.runPreview.hidden,true);
});

test('resume reuses the progress cursor and key, and cancellation renders task totals', async () => {
    let finish;
    const panel = await setup({
        cryptoApi:fakeCrypto(),
        onRun:() => new Promise(resolve => { finish = resolve; }),
        onProgress:({after}) => ({state:'waiting',events:[
            {seq:after+1,event:'review',attempt:1},
        ],frame:{number:1,age_ms:0,jpeg:'YWJj'}}),
    });
    panel.type('Команда');
    const first = panel.send();
    await panel.tick();
    assert.equal(panel.elements.runFrame.getAttribute('src'),null);
    finish({...review,attempt:1,task_id:'trace'});
    await first;
    const cancel = panel.approvals()[0].children[1];
    cancel.onclick();
    await panel.tick();
    assert.deepEqual(panel.calls.map(([action,body]) => [action,body.after]),[
        ['run',undefined],['progress',0],['run',undefined],['progress',1],
    ]);
    assert.deepEqual(panel.calls[2][1],{token:'review-token',approve:false});
    assert.ok(panel.headers.every(header => header['X-Tabrin-Run'] === panel.headers[0]['X-Tabrin-Run']));
    finish({cancelled:true,task_id:'trace',attempt:1,task_ms:84,user_wait_ms:1234,task_calls:1,task_tokens:null});
    await settle();
    assert.equal(panel.elements.state.textContent,'Отменено');
    assert.match(panel.elements.taskTrace.textContent,/Попытка 1 · Задача trace/);
    assert.equal(panel.elements.task_ms.textContent,'0,08 с');
    assert.equal(panel.elements.user_wait_ms.textContent,'1,23 с');
    assert.equal(panel.elements.task_calls.textContent,'1');
    assert.equal(panel.elements.task_tokens.textContent,'нет данных');
});

test('a late progress response is ignored across tasks and cannot restore a removed preview', async () => {
    let finish, resolvePoll, signal, polls = 0;
    const panel = await setup({
        cryptoApi:fakeCrypto(),
        onRun:() => new Promise(resolve => { finish = resolve; }),
        onProgress:(_, requestSignal) => {
            polls++;
            signal = requestSignal;
            return new Promise(resolve => { resolvePoll = resolve; });
        },
    });
    panel.elements.previewEnabled.checked = true;
    panel.type('Первая задача');
    const first = panel.send();
    await panel.tick();
    finish(report);
    await first;
    assert.equal(signal.aborted,true);

    panel.type('Новая задача');
    const second = panel.send();
    await panel.tick();
    assert.equal(polls,1);
    resolvePoll({state:'running',events:[{seq:1,event:'input'}],frame:{number:1,jpeg:'YWJj'}});
    await settle();
    assert.equal(panel.elements.runFrame.getAttribute('src'),null);
    await panel.tick();
    assert.equal(polls,2);
    finish(report);
    await second;
    resolvePoll({state:'running',events:[],frame:{number:2,jpeg:'YWJj'}});
    await settle();
    assert.equal(panel.elements.runFrame.getAttribute('src'),null);
});

test('technical metrics place overlapping activity in independent tracks', async () => {
    const panel = await setup({onRun:() => ({
        ...report,total_ms:100,planner_calls:1,decision_calls:0,dexter_calls:1,tokens:12,
        planning:'stream',stream_fallback:true,stream_fallback_reason:'Поток оборвался',
        events:[
            {event:'request',ms:0},{event:'prediction',ms:25},{event:'input_started',ms:50},
            {event:'input',ms:55},{event:'prediction_end',ms:65},{event:'response',ms:80},
        ],
    })});
    panel.type('Команда');
    await panel.send();
    assert.equal(panel.elements.breakdown.hidden,true);
    assert.match(panel.elements.planningResult.textContent,/Поток оборвался/);
    const tracks = panel.elements.runTimeline.children.filter(child => child.className?.startsWith('timelineTrack'));
    assert.deepEqual(tracks.map(track => track.children.map(bar => [bar.style.left,bar.style.width])),[
        [['0%','80%']],[['25%','40%']],[['50%','5%']],
    ]);
    assert.match(panel.elements.roleMetrics.children[0].textContent,/Планировщик · запросы 1 · токены 12/);
    assert.match(panel.elements.roleMetrics.children.at(-1).textContent,/Стоимость · нет данных/);
});


test('holding a key buffers the final phrase until release and sends it only once', async () => {
    const panel = await setup({onRun:() => ({...report, first_action_ms:42})});
    panel.mode('hold');
    assert.equal(panel.mic(),undefined);
    assert.match(panel.elements.voiceStatus.textContent,/Удерживайте/);
    const key = {key:' ',preventDefault() {}};
    panel.elements.voice.onkeydown(key);
    const speech = panel.sessions[0];
    speech.result('второй',false);
    speech.result('нет, первый',false);
    speech.onspeechend();
    speech.result('первый',true);
    speech.onend();
    assert.deepEqual(panel.calls,[]);
    panel.elements.voice.onkeyup(key);
    speech.result('первый',true);
    await settle();
    assert.equal(panel.calls.length,1);
    assert.equal(panel.calls[0][1].goal,'первый');
    assert.match(panel.elements.voiceTiming.textContent,/конец речи → текст \d+ мс.*первый ввод от старта задачи 42 мс/);
});

test('hold release flushes pending recognition, and capture cancellation suppresses late results', async () => {
    const panel = await setup();
    panel.mode('hold');
    panel.mic();
    const voice = panel.elements.voice;
    voice.setPointerCapture = () => {};
    const pointer = {isPrimary:true,button:0,pointerId:7};
    voice.onpointerdown(pointer);
    const first = panel.sessions[0];
    first.result('команда один',false);
    voice.onpointercancel(pointer);
    first.result('команда один',true);
    assert.equal(first.aborted,1);
    assert.deepEqual(panel.calls,[]);

    voice.onpointerdown(pointer);
    const second = panel.sessions[1];
    second.result('команда два',false);
    voice.onpointerup(pointer);
    voice.onlostpointercapture(pointer);
    assert.equal(second.stopped,1);
    assert.equal(second.aborted,0);
    second.result('команда два',true);
    await settle();
    assert.equal(panel.calls.length,1);
    assert.equal(panel.calls[0][1].goal,'команда два');
});

test('local speech mode sets processLocally and never falls back when Russian is unavailable', async () => {
    const panel = await setup({localSpeech:true});
    panel.elements.voiceLocal.checked = true;
    const speech = panel.mic();
    assert.equal(speech.processLocally,true);
    assert.match(panel.prompts[0],/только на устройстве/);
    speech.onerror({error:'language-not-supported'});
    speech.result('поздняя команда',true);
    assert.equal(panel.sessions.length,1);
    assert.equal(speech.aborted,1);
    assert.match(panel.elements.voiceStatus.textContent,/Русский пакет.*недоступен/);
    assert.deepEqual(panel.calls,[]);
});

test('typed correction stops the old task, preserves the draft and discards late approval after a failed stop', async () => {
    let finish;
    const panel = await setup({
        onRun:() => new Promise(resolve => { finish = resolve; }),
        onStop:() => { throw Error('Simulated stop failure'); },
    });
    panel.type('Старая цель');
    const running = panel.send();
    await settle();
    panel.type('Исправленная цель');
    await settle();
    finish(review);
    await running;
    assert.deepEqual(panel.calls.map(([action]) => action),['run','stop','discard']);
    assert.equal(panel.approvals().length,0);
    assert.equal(panel.elements.goal.value,'Исправленная цель');
});

test('spoken correction during a run asks for stop and saves a draft without relaunching', async () => {
    let finish;
    const panel = await setup({onRun:() => new Promise(resolve => { finish = resolve; })});
    panel.mode('command');
    panel.type('Старая цель');
    const running = panel.send();
    await settle();
    const speech = panel.mic();
    speech.result('изменённая задача',false);
    assert.deepEqual(panel.calls.map(([action]) => action),['run']);
    speech.result('изменённая задача',true);
    speech.result('изменённая задача',true);
    finish({...report, verified:true});
    await running;
    assert.deepEqual(panel.calls.map(([action]) => action),['run','stop']);
    assert.equal(panel.elements.goal.value,'изменённая задача');
    assert.match(panel.elements.voiceStatus.textContent,/Исправление сохранено/);
});

test('spoken ordinal on a clarification answers with the local choice and existing token', async () => {
    const panel = await setup({onRun:body => body.token ? report : {
        ...question,choices:[{name:'Рабочее окно'},{name:'Запасное окно'}],
    }});
    panel.mode('command');
    panel.type('Исходная команда');
    await panel.send();
    const speech = panel.mic();
    speech.result('второй',false);
    speech.result('первый',true);
    await settle();
    assert.deepEqual(panel.calls.at(-1),['run',{token:'question-token',answer:'#1'}]);
});

test('native review survives end and a missing frame clears the running preview', async () => {
    let finish, polls = 0;
    const responses = [
        {state:'running',events:[{seq:1,event:'prediction'}],frame:{number:4,age_ms:10,jpeg:'YWJj'}},
        {state:'running',events:[],frame:null},
        {state:'waiting',events:[{seq:2,event:'review'},{seq:3,event:'end'}],frame:null},
        {state:'waiting',events:[{seq:4,event:'response'}],frame:{number:5,age_ms:5,jpeg:'YWJj'}},
    ];
    const panel = await setup({cryptoApi:fakeCrypto(),onProgress:() => responses[polls++],
        onRun:() => new Promise(resolve => { finish = resolve; }),
    });
    panel.elements.previewEnabled.checked = true;
    panel.type('Команда');
    const running = panel.send();
    await panel.tick();
    const src = panel.elements.runFrame.getAttribute('src');
    assert.ok(src);
    await panel.tick();
    assert.equal(panel.elements.runFrame.getAttribute('src'),null);
    await panel.tick();
    assert.equal(panel.elements.runFrame.getAttribute('src'),null);
    assert.match(panel.elements.chat.children.at(-1).textContent,/Ожидаем подтверждения/);
    await panel.tick();
    assert.equal(panel.elements.runFrame.getAttribute('src'),null);
    assert.match(panel.elements.chat.children.at(-1).textContent,/Ожидаем подтверждения/);
    finish({cancelled:true});
    await running;
});

test('late frame cannot reappear after stop failure or pagehide', async () => {
    let finish, resolvePoll;
    const frame = {number:4,age_ms:8,jpeg:'YWJj'};
    const panel = await setup({
        cryptoApi:fakeCrypto(),
        onRun:() => new Promise(resolve => { finish = resolve; }),
        onProgress:({after}) => after ? new Promise(resolve => { resolvePoll = resolve; })
            : {state:'running',events:[
                {seq:1,event:'press_frame',attempt:1,step_id:1,source_number:3,decision_frame_id:2},
            ],frame},
        onStop:() => { throw Error('Simulated stop failure'); },
    });
    panel.elements.previewEnabled.checked = true;
    panel.type('Команда');
    const running = panel.send();
    await panel.tick();
    assert.ok(panel.elements.runFrame.getAttribute('src'));
    assert.match(panel.elements.frameInfo.textContent,/нажатие по кадру №2/);
    await panel.tick();
    panel.escape();
    await settle();
    assert.equal(panel.elements.runFrame.getAttribute('src'),null);
    assert.equal(panel.elements.frameInfo.textContent,'');
    resolvePoll({state:'running',events:[
        {seq:2,event:'press_frame',attempt:1,step_id:2,source_number:4,decision_frame_id:3},
    ],frame});
    await settle();
    await panel.tick();
    panel.windowEvents.pagehide();
    resolvePoll({state:'running',events:[],frame});
    await settle();
    assert.equal(panel.elements.runFrame.getAttribute('src'),null);
    assert.equal(panel.elements.frameInfo.textContent,'');
    finish(report);
    await running;
});


test('space hold sends only on release of the original key, despite Enter and pointer input', async () => {
    const panel = await setup();
    panel.mode('hold');
    panel.mic();
    const voice = panel.elements.voice;
    const space = {key:' ',code:'Space',preventDefault() {}};
    const enter = {key:'Enter',code:'Enter',preventDefault() {}};
    const pointer = {button:0,isPrimary:true,pointerId:7};
    voice.onkeydown(space);
    panel.sessions[0].result('одна команда',true);
    voice.onkeydown(enter);
    voice.onkeyup(enter);
    voice.onpointerdown(pointer);
    voice.onpointerup(pointer);
    voice.onlostpointercapture(pointer);
    assert.deepEqual(panel.calls,[]);
    assert.equal(panel.sessions.length,1);

    voice.onkeyup(space);
    await settle();
    assert.equal(panel.calls.length,1);
    assert.equal(panel.calls[0][1].goal,'одна команда');
});

test('Enter and numpad Enter stay distinct through key release', async () => {
    const panel = await setup();
    panel.mode('hold');
    panel.mic();
    const voice = panel.elements.voice;
    const main = {key:'Enter',code:'Enter',preventDefault() {}};
    const numpad = {key:'Enter',code:'NumpadEnter',preventDefault() {}};
    voice.onkeydown(numpad);
    panel.sessions[0].result('команда с цифровой клавиатуры',true);
    voice.onkeyup(main);
    assert.deepEqual(panel.calls,[]);
    voice.onkeyup(numpad);
    await settle();
    assert.equal(panel.calls.length,1);
});

test('pointer hold ignores key releases and pointer events from a different identifier', async () => {
    const panel = await setup();
    panel.mode('hold');
    panel.mic();
    const voice = panel.elements.voice;
    voice.setPointerCapture = () => {};
    const pointer = {button:0,isPrimary:true,pointerId:7};
    const otherPointer = {...pointer,pointerId:8};
    const space = {key:' ',code:'Space',preventDefault() {}};
    voice.onpointerdown(pointer);
    const speech = panel.sessions[0];
    speech.result('команда с мыши',true);
    voice.onkeydown(space);
    voice.onkeyup(space);
    voice.onpointerup(otherPointer);
    voice.onpointercancel(otherPointer);
    voice.onlostpointercapture(otherPointer);
    assert.deepEqual(panel.calls,[]);
    assert.equal(speech.aborted,0);

    voice.onpointerup(pointer);
    await settle();
    assert.equal(panel.calls.length,1);
    assert.equal(panel.calls[0][1].goal,'команда с мыши');
});

test('loss of the original pointer, button blur, window blur and pagehide cancel buffered phrases', async () => {
    for (const reason of ['pointer','button','window','pagehide']) {
        const panel = await setup();
        panel.mode('hold');
        panel.mic();
        const voice = panel.elements.voice;
        voice.setPointerCapture = () => {};
        const pointer = {button:0,isPrimary:true,pointerId:7};
        const key = {key:' ',code:'Space',preventDefault() {}};
        if (reason === 'pointer') voice.onpointerdown(pointer);
        else voice.onkeydown(key);
        const speech = panel.sessions[0];
        speech.result('отменённая фраза',true);
        if (reason === 'pointer') voice.onlostpointercapture(pointer);
        if (reason === 'button') voice.onblur();
        if (reason === 'window') panel.windowEvents.blur();
        if (reason === 'pagehide') panel.windowEvents.pagehide();
        voice.onpointerup(pointer);
        voice.onkeyup(key);
        speech.result('опоздавший финал',true);
        await settle();
        assert.equal(speech.aborted,1);
        assert.equal(voice.attributes['aria-pressed'],'false');
        assert.deepEqual(panel.calls,[],reason);
    }
});


test('preview speed is available only with preview and persists without changing the run body', async () => {
    const saved = new Map();
    const storage = {getItem:key => saved.get(key),setItem:(key,value) => saved.set(key,value)};
    let finish;
    const panel = await setup({storage,cryptoApi:fakeCrypto(),onRun:() => new Promise(resolve => { finish = resolve; })});
    const {elements} = panel;
    const options = html.match(/<select id="previewFps">(.*?)<\/select>/)[1];
    assert.deepEqual([...options.matchAll(/value="(\d+)"/g)].map(([,value]) => Number(value)),[1,2,4,8]);
    assert.equal(elements.previewFps.value,'4');
    assert.equal(elements.previewRateSetting.hidden,true);
    assert.equal(elements.previewFps.disabled,true);

    let body;
    for (const [preview,fps,interval] of [[false,1,250],[true,4,250],[true,1,1000],[true,2,500],[true,8,125]]) {
        elements.previewEnabled.checked = preview;
        elements.previewEnabled.onchange();
        assert.equal(elements.previewRateSetting.hidden,!preview);
        assert.equal(elements.previewFps.disabled,!preview);
        elements.previewFps.value = String(fps);
        if (preview) elements.previewFps.onchange();
        panel.type('Синтетическая команда');
        const running = panel.send();
        const runCall = panel.calls.at(-1);
        assert.equal(runCall[0],'run');
        body ??= runCall[1];
        assert.deepEqual(runCall[1],body);
        assert.equal(panel.headers.at(-1)['X-Tabrin-Preview'],preview ? '1' : undefined);
        assert.equal(panel.pollDelays.at(-1),interval);
        await panel.tick();
        assert.equal(panel.pollDelays.at(-1),interval);
        finish(report);
        await running;
    }

    const reopened = await setup({storage,cryptoApi:fakeCrypto()});
    assert.equal(reopened.elements.previewFps.value,'8');
    assert.equal(reopened.elements.previewEnabled.checked,false);
    assert.equal(reopened.elements.previewRateSetting.hidden,true);
});

test('press frame identifies the decision separately from the live preview and expires with its context', async () => {
    let finish, polls = 0;
    const frame = {number:7,source_number:3,age_ms:32,jpeg:'YWJj'};
    const press = {event:'press_frame',attempt:1,step_id:2,source_number:1,decision_frame_id:5,frame_id:7};
    const input = {event:'input',attempt:1,step_id:3};
    const nextFrame = {...frame,number:8,source_number:4,age_ms:42,jpeg:'ZGVm'};
    const responses = [
        {events:[{...press,seq:2},{...input,step_id:2,seq:1}],frame},
        {events:[],frame:nextFrame},
        {events:[{...input,seq:3}],frame},
        {events:[{...press,seq:4,step_id:3,decision_frame_id:undefined}],frame},
        {events:[{...press,seq:5,step_id:3,source_number:0}],frame},
        {events:[{...press,seq:6,step_id:0}],frame},
        {events:[{...press,seq:7,step_id:3,source_number:9,decision_frame_id:10}],frame},
        {events:[],frame:null},
        {events:[],frame},
        {events:[{...press,seq:8}],frame},
        {events:[{event:'start',attempt:2,seq:9},{...press,seq:10}],frame},
        {events:[{...press,attempt:2,seq:11}],frame},
        {events:[{...press,attempt:2,seq:12}],frame},
    ];
    const panel = await setup({
        cryptoApi:fakeCrypto(),onRun:() => new Promise(resolve => { finish = resolve; }),
        onProgress:() => ({state:'running',...responses[polls++]}),
    });
    const {elements} = panel;
    elements.previewEnabled.checked = true;
    panel.type('Команда');
    const running = panel.send();
    const live = 'Кадр №7 · возраст 32 мс · кадр потока Dexter №3';
    const decision = 'Шаг 2 · нажатие по кадру №5 (Dexter №1)';
    for (const [index,caption] of [
        [0,live+'\n'+decision],
        [1,'Кадр №8 · возраст 42 мс · кадр потока Dexter №4\n'+decision],
        [2,live],[3,live],[4,live],[5,live],
        [6,live+'\nШаг 3 · нажатие по кадру №10 (Dexter №9)'],
        [7,''],[8,live],[9,live+'\n'+decision],[10,live],[11,live+'\n'+decision],
    ]) {
        await panel.tick();
        assert.equal(elements.frameInfo.textContent,caption);
        const jpeg = responses[index].frame?.jpeg;
        assert.equal(elements.runFrame.getAttribute('src'),jpeg ? 'data:image/jpeg;base64,'+jpeg : null);
    }
    elements.previewEnabled.checked = false;
    elements.previewEnabled.onchange();
    assert.equal(elements.frameInfo.textContent,'');
    await panel.tick();
    assert.equal(elements.frameInfo.textContent,'');
    assert.equal(elements.runFrame.getAttribute('src'),null);
    finish(report);
    await running;
});

test('preview clears on a forbidden response and transport error while polling keeps its cursor', async () => {
    let finish, polls = 0;
    const frame = {number:3,source_number:12,age_ms:32,jpeg:'YWJj'};
    const panel = await setup({cryptoApi:fakeCrypto(),onRun:() => new Promise(resolve => { finish = resolve; }),
        onProgress:() => {
            polls++;
            if (polls === 2) return {status:403,detail:'Forbidden'};
            if (polls === 4) throw Error('Connection lost');
            return {state:'running',events:[
                {seq:1,event:'press_frame',attempt:1,step_id:1,source_number:12,decision_frame_id:2},
            ],frame};
        },
    });
    panel.elements.previewEnabled.checked = true;
    panel.elements.previewEnabled.onchange();
    panel.type('Команда');
    const running = panel.send();
    const live = 'Кадр №3 · возраст 32 мс · кадр потока Dexter №12';
    for (const caption of [live+'\nШаг 1 · нажатие по кадру №2 (Dexter №12)','',live,'']) {
        await panel.tick();
        assert.equal(panel.elements.runPreview.hidden,!caption);
        assert.equal(panel.elements.runFrame.getAttribute('src'),caption ? 'data:image/jpeg;base64,YWJj' : null);
        assert.equal(panel.elements.frameInfo.textContent,caption);
    }
    assert.deepEqual(panel.calls.filter(([action]) => action === 'progress').map(([,body]) => body.after),[0,1,1,1]);
    finish(report);
    await running;
});

test('offline and a context change clear the frame and reject obsolete responses', async () => {
    let finish, resolvePoll, polls = 0;
    const frame = {number:3,age_ms:32,jpeg:'YWJj'};
    const response = {state:'running',events:[
        {seq:1,event:'press_frame',attempt:1,step_id:1,source_number:12,decision_frame_id:2},
    ],frame};
    const panel = await setup({cryptoApi:fakeCrypto(),
        onRun:() => new Promise(resolve => { finish = resolve; }),
        onProgress:() => ++polls === 1 ? response : new Promise(resolve => { resolvePoll = resolve; }),
    });
    const {elements} = panel;
    elements.previewEnabled.checked = true;
    panel.type('Команда');
    const running = panel.send();
    await panel.tick();
    assert.equal(elements.runPreview.hidden,false);
    assert.match(elements.frameInfo.textContent,/нажатие по кадру №2/);
    await panel.tick();
    panel.windowEvents.offline();
    assert.equal(elements.runFrame.getAttribute('src'),null);
    assert.equal(elements.frameInfo.textContent,'');
    panel.windowEvents.online();
    resolvePoll({...response,events:[{...response.events[0],seq:2}]});
    await settle();
    assert.equal(elements.runFrame.getAttribute('src'),null);

    await panel.tick();
    resolvePoll(response);
    await settle();
    assert.equal(elements.runPreview.hidden,false);
    assert.equal(elements.frameInfo.textContent,'Кадр №3 · возраст 32 мс');
    await panel.tick();
    elements.scene.value = 'canvas';
    elements.scene.onchange();
    assert.equal(elements.runFrame.getAttribute('src'),null);
    resolvePoll(response);
    await settle();
    await panel.tick();
    resolvePoll(response);
    await settle();
    assert.equal(elements.runFrame.getAttribute('src'),null);
    finish(report);
    await running;
});


function chooseLocalSpeech(panel,checked = true) {
    panel.elements.voiceLocal.checked = checked;
    panel.elements.voiceLocal.onchange();
}

test('availability is checked with GET only after local opt in and permission precedes audio', async () => {
    const panel = await setup({tabrinSpeech:true,onAvailability:() => ({available:true})});
    assert.match(html,/<script src="\/sky_voice_local\.js"><\/script>\s*<script src="\/skydrive\.js"><\/script>/);
    assert.deepEqual(panel.probes,[]);
    const ordinary = panel.mic();
    assert.equal(ordinary.backend,'browser');
    assert.match(panel.prompts[0],/службе распознавания/);
    assert.deepEqual(panel.probes,[]);

    chooseLocalSpeech(panel);
    assert.equal(ordinary.aborted,1);
    assert.equal(panel.elements.voice.disabled,true);
    await settle();
    assert.equal(panel.probes.length,1);
    assert.equal(panel.probes[0].method,'GET');
    assert.equal(panel.probes[0].headers['X-Tabrin-Panel'],'desktop');
    assert.equal(Object.hasOwn(panel.probes[0],'body'),false);
    assert.equal(panel.sessions.length,1);
    assert.match(panel.elements.voiceLocalHelp.textContent,/Звук передаётся локальному Tabrin/);
    const local = panel.mic();
    assert.equal(local.backend,'tabrin');
    assert.match(panel.prompts[1],/Звук передаётся локальному Tabrin/);
    local.onaudiostart();
    assert.match(panel.elements.voiceStatus.textContent,/Звук передаётся локальному Tabrin/);
    panel.mic();
});

test('local speech failures explain the cause, preserve the draft and accept one typed command', async () => {
    for (const [error,reason,pattern] of [
        ['not-allowed','capture-start',/доступ к микрофону/i],
        ['not-allowed','permission-revoked',/отозван/i],
        ['audio-capture','device-missing',/не найден/i],
        ['audio-capture','device-lost',/отключён/i],
        ['network','socket-closed',/соединение/i],
        ['no-speech','no-speech',/речь/i],
    ]) {
        const panel = await setup({tabrinSpeech:true,onAvailability:() => ({available:true})});
        chooseLocalSpeech(panel);
        await settle();
        panel.type('Тестовый черновик');
        const speech = panel.mic();
        speech.onerror({error,reason});
        speech.result('Опоздавшая команда',true,{session:'old',seq:1});
        assert.match(panel.elements.voiceStatus.textContent,pattern);
        assert.equal(panel.elements.voice.attributes['aria-pressed'],'false');
        assert.equal(panel.elements.goal.value,'Тестовый черновик');
        assert.deepEqual(panel.calls,[]);
        await panel.send();
        assert.equal(panel.calls.filter(call=>call[0]==='run').length,1);
    }
});

test('missing Tabrin uses browser local speech only and a Tabrin error never opens another provider', async () => {
    for (const available of [false,true]) {
        const panel = await setup({tabrinSpeech:true,localSpeech:true,onAvailability:() => ({available})});
        chooseLocalSpeech(panel);
        await settle();
        const speech = panel.mic();
        assert.equal(speech.backend,available ? 'tabrin' : 'browser');
        if (!available) assert.equal(speech.processLocally,true);
        speech.onerror({error:'service-not-allowed',reason:'unavailable'});
        speech.result('Опоздавшая команда',true,{session:'old',seq:1});
        assert.equal(panel.sessions.length,1);
        assert.equal(panel.elements.voice.attributes['aria-pressed'],'false');
        assert.deepEqual(panel.calls,[]);
    }
    const denied = await setup({allow:false,tabrinSpeech:true,onAvailability:() => ({available:true})});
    chooseLocalSpeech(denied);
    await settle();
    assert.equal(denied.mic(),undefined);
    assert.equal(denied.sessions.length,0);

    const blocked = await setup({tabrinSpeech:true,onAvailability:() => { throw Error('Offline'); }});
    chooseLocalSpeech(blocked);
    await settle();
    assert.equal(blocked.mic(),undefined);
    assert.match(blocked.elements.voiceStatus.textContent,/Локальное распознавание недоступно/);
    assert.equal(blocked.sessions.length,0);
});

test('a late availability response cannot activate Tabrin after a selection change or closure', async () => {
    const pending = [];
    const panel = await setup({tabrinSpeech:true,localSpeech:true,
        onAvailability:() => new Promise(resolve => { pending.push(resolve); }),
    });
    chooseLocalSpeech(panel);
    chooseLocalSpeech(panel,false);
    chooseLocalSpeech(panel);
    assert.equal(panel.probes[0].signal.aborted,true);
    pending[1]({available:false});
    await settle();
    pending[0]({available:true});
    await settle();
    assert.equal(panel.mic().backend,'browser');
    assert.equal(panel.sessions[0].processLocally,true);

    chooseLocalSpeech(panel);
    panel.windowEvents.pagehide();
    assert.equal(panel.probes[2].signal.aborted,true);
    pending[2]({available:true});
    await settle();
    assert.equal(panel.sessions.length,1);
    assert.equal(panel.sessions[0].aborted,1);
});


test('Tabrin rejects results from stale sessions and uses the final speech-end timestamp', async () => {
    let now = 1000;
    const panel = await setup({tabrinSpeech:true,onAvailability:() => ({available:true}),
        clock:{now:() => now},onRun:() => ({...report,first_action_ms:42}),
    });
    panel.mode('command');
    chooseLocalSpeech(panel);
    await settle();
    const speech = panel.mic();
    speech.result('второй',false,{session:'current',seq:4});
    speech.result('повтор',false,{session:'current',seq:4});
    speech.result('из другого сеанса',true,{session:'old',seq:5});
    speech.result('устарело',true,{session:'current',seq:3});
    assert.equal(panel.elements.voicePreview.textContent,'второй');
    assert.deepEqual(panel.calls,[]);
    speech.onspeechend({speechEndTime:950});
    speech.result('первый',true,{session:'current',seq:4,speechEndTime:900});
    speech.result('повтор',true,{session:'current',seq:5});
    await settle();
    assert.equal(panel.calls.length,1);
    assert.equal(panel.calls[0][1].goal,'первый');
    assert.match(panel.elements.voiceTiming.textContent,/конец речи → текст 100 мс.*первый ввод от старта задачи 42 мс/);

    const next = panel.mic();
    next.onspeechend({});
    now = 1100;
    next.result('следующая команда',true,{session:'next',seq:1});
    await settle();
    assert.match(panel.elements.voiceTiming.textContent,/конец речи → текст нет данных/);
});

test('permission revoked while holding suppresses release and editing partial and final results', async () => {
    for (const mode of ['release','event','edit','partial']) {
        const panel = await setup({tabrinSpeech:true,onAvailability:() => ({available:true})});
        panel.mode('hold');
        chooseLocalSpeech(panel);
        await settle();
        panel.type('Черновик');
        panel.mic();
        const key = {key:' ',preventDefault() {}};
        panel.elements.voice.onkeydown(key);
        const speech = panel.sessions[0];
        const permission = {status:new EventTarget(),revoked:false};
        speech.result('второй',mode!=='partial',{session:'old',seq:1,permission});
        if (mode!=='partial') speech.onend();
        permission.revoked = true;
        if (mode==='event') permission.status.dispatchEvent(new Event('change'));
        if (mode==='edit' || mode==='partial') panel.elements.voiceEdit.onclick();
        panel.elements.voice.onkeyup(key);
        await settle();
        assert.deepEqual(panel.calls,[]);
        assert.equal(panel.elements.goal.value,'Черновик');
        assert.match(panel.elements.voiceStatus.textContent,/отозван/);
    }
});

test('Tabrin cancellation preserves text and suppresses callbacks after an explicit stop of recognition', async () => {
    const panel = await setup({tabrinSpeech:true,onAvailability:() => ({available:true})});
    panel.mode('command');
    chooseLocalSpeech(panel);
    await settle();
    panel.type('Текстовый черновик');
    const speech = panel.mic();
    speech.result('пока без финала',false,{session:'old',seq:0});
    panel.mic();
    speech.result('поздний финал',true,{session:'old',seq:1});
    speech.onend();
    assert.equal(speech.aborted,1);
    assert.equal(panel.elements.goal.value,'Текстовый черновик');
    assert.deepEqual(panel.calls,[]);
});

test('Tabrin stop with a full stop interrupts the current task and discards late approval', async () => {
    let finish;
    const panel = await setup({tabrinSpeech:true,onAvailability:() => ({available:true}),
        onRun:() => new Promise(resolve => { finish = resolve; }),
    });
    panel.mode('command');
    chooseLocalSpeech(panel);
    await settle();
    panel.type('Выполни задачу');
    const running = panel.send();
    await settle();

    const speech = panel.mic();
    speech.result('стоп.',false,{session:'interrupt',seq:1});
    assert.deepEqual(panel.calls.map(([action]) => action),['run']);
    speech.result('стоп.',true,{session:'interrupt',seq:2});
    speech.result('стоп.',true,{session:'interrupt',seq:3});
    finish(review);
    await running;
    assert.deepEqual(panel.calls.map(([action]) => action),['run','stop','discard']);
    assert.equal(panel.approvals().length,0);
});


const journeyGoal = 'Покажи код для получения оплаченного заказа в пункте выдачи.';

function journeyReport(kinds = Array(5).fill('advance'), deviations = []) {
    let progress = 0;
    const attempts = kinds.map((kind,index) => {
        if (kind === 'advance') progress++;
        return {kind,label:kind === 'miss' ? '' : 'Цель '+(index+1),progress,ms:(index+1)*25};
    });
    const extra = kinds.length-5;
    const steps = attempts.map((attempt,index) => ({
        action:'click',source:'dexter',label:attempt.label,ms:25,verified:attempt.kind !== 'miss',
        choice:deviations.includes(index) || !attempt.label ? 'Выбор '+(index+1) : attempt.label,
    }));
    const offTarget = attempts.filter((attempt,index) => attempt.label && attempt.label !== steps[index].choice).length;
    return {
        ...report,scene:'journey',ok:true,verified:true,completed:true,steps,
        field:{
            ok:true,seed:0,run_id:'demo-run',progress,required:5,
            misses:kinds.filter(kind => kind === 'miss').length,
            wrong_turns:kinds.filter(kind => kind === 'detour').length,
            returns:kinds.filter(kind => kind === 'back').length,
            extra_clicks:Math.max(0,extra),off_target:offTarget,first_pass:extra === 0 && !offTarget,
            recovered:extra > 0 || offTarget > 0,attempts,
        },
    };
}

test('journey benchmark has a fixed goal, Windows default and a browser alternative', async () => {
    const panel = await setup({onRun:() => journeyReport()});
    const {elements} = panel;
    assert.match(html,/<option value="journey">Маршрут · 5 действий<\/option>/);
    assert.match(html,/<button[^>]*data-scene="journey">Маршрут · 5 действий<\/button>/);
    panel.type('Мой черновик');
    elements.planning.value = 'stream';
    await panel.scene('journey');
    assert.equal(elements.goal.readOnly,true);
    assert.equal(elements.goal.value,journeyGoal);
    assert.equal(elements.canvasSource.hidden,false);
    assert.equal(elements.engine.disabled,true);
    assert.equal(elements.pointer.parentElement.hidden,true);
    assert.equal(elements.planning.parentElement.hidden,true);
    assert.equal(elements.voice.disabled,true);
    await panel.send();
    assert.deepEqual(panel.calls.at(-1),['run',{
        provider:'dream',model:'test',scene:'journey',mode:'batch',engine:'direct',goal:journeyGoal,
        surface:'windows',planning:'batch',pointer:'locate',
    }]);
    assert.equal(elements.goal.value,journeyGoal);
    elements.surface.value = 'browser';
    elements.surface.onchange();
    panel.type('Произвольный текст');
    await panel.send();
    assert.deepEqual(panel.calls.at(-1)[1],{
        provider:'dream',model:'test',scene:'journey',mode:'batch',engine:'direct',goal:journeyGoal,
        surface:'browser',planning:'batch',pointer:'locate',
    });
    await panel.scene('auto');
    assert.equal(elements.goal.value,'Мой черновик');
    assert.equal(elements.goal.readOnly,false);
});

test('verified journey reports first-pass and recovered success with complete counters and traces', async () => {
    for (const [kinds, classification] of [
        [Array(5).fill('advance'),'С первой попытки'],
        [['advance','miss','detour','back','advance','advance','advance','advance'],'С исправлением'],
    ]) {
        const response = journeyReport(kinds);
        if (kinds.length > 5) { response.field.seed = 2147483647; response.input_sent = true; }
        const panel = await setup({onRun:() => response});
        await panel.scene('journey');
        await panel.send();
        const lines = panel.elements.chat.children.at(-1).children.map(child => child.textContent);
        const summary = lines.find(line => line.includes('Выполнено 5 из 5'));
        assert.equal(lines[0],'Маршрут пройден · 5 из 5');
        assert.equal(panel.elements.state.textContent,lines[0]);
        assert.match(summary,new RegExp(classification));
        for (const [label,key] of [
            ['Промахи','misses'],['Лишние клики','extra_clicks'],['Ошибки выбора','wrong_turns'],['Возвраты','returns'],
            ['Отклонения от выбора','off_target'],
        ]) assert.match(summary,new RegExp(label+' '+response.field[key]));
        assert.match(summary,new RegExp('Seed '+response.field.seed+' · Прогон demo-run'));
        assert.doesNotMatch(summary,/Не повторяйте/);
        assert.equal(lines.filter(line => /^Клик \d+ /.test(line)).length,kinds.length);
        if (kinds.length > 5) {
            assert.ok(lines.some(line => /Клик 2 · Промах · 1 из 5/.test(line)));
            assert.ok(lines.some(line => /Тупик/.test(line)));
            assert.ok(lines.some(line => /Возврат ·/.test(line)));
        }
    }
});

test('journey does not claim success when any verification evidence is missing or inconsistent', async () => {
    for (const change of [
        data => { data.ok = false; },
        data => { data.verified = false; },
        data => { data.completed = false; },
        data => { data.field.ok = false; },
        data => { data.field.progress = 4; },
        data => { data.field.required = 4; },
        data => { data.field.attempts[0].kind = 'miss'; },
        data => { data.steps.pop(); },
        data => { data.field.attempts.push({...data.field.attempts[0]}); data.steps.push({...data.steps[0]}); },
        data => { data.error_code = 'stopped'; },
        data => { data.error = 'Поле изменилось'; },
    ]) {
        const response = journeyReport();
        change(response);
        const panel = await setup({onRun:() => response});
        await panel.scene('journey');
        await panel.send();
        const lines = panel.elements.chat.children.at(-1).children.map(child => child.textContent);
        assert.notEqual(panel.elements.state.textContent,'Выполнено');
        assert.doesNotMatch(panel.elements.state.textContent,/Маршрут пройден/);
        assert.doesNotMatch(lines.join(' '),/Маршрут пройден|С первой попытки|С исправлением|С отклонением/);
        assert.ok(lines.some(line => line.includes('Выполнено '+response.field.progress+' из 5')));
        if (response.error) assert.equal(lines[0],response.error);
    }
});


test('journey separates a five-click deviation from recovery and keeps blank misses separate', async () => {
    for (const [kinds,deviations,classification] of [
        [Array(5).fill('advance'),[0],'С отклонением'],
        [['advance','detour','miss','back','advance','advance','advance','advance'],[1,2],'С исправлением'],
    ]) {
        const response = journeyReport(kinds,deviations);
        const panel = await setup({onRun:() => response});
        await panel.scene('journey');
        await panel.send();
        const lines = panel.elements.chat.children.at(-1).children.map(child => child.textContent);
        const summary = lines.find(line => line.includes('Отклонения от выбора'));
        assert.equal(lines[0],'Маршрут пройден · 5 из 5');
        assert.match(summary,/Отклонения от выбора 1/);
        assert.ok(summary.includes(classification));
        assert.doesNotMatch(summary,/С первой попытки/);
        const click = deviations[0]+1;
        assert.ok(lines.some(line => line.includes('выбрано «Выбор '+click+'» · нажато «Цель '+click+'»')));
        if (kinds.length > 5) assert.match(summary,/Промахи 1 · Выполнено/);
    }
});

test('journey rejects inconsistent progress, branches and reported deviation counts', async () => {
    const clean = () => journeyReport();
    const corrected = () => journeyReport(['advance','detour','miss','back','advance','advance','advance','advance']);
    const cases = [
        [clean,data => { data.steps[0].choice = 'Другая кнопка'; }],
        [clean,data => { data.field.off_target = 1; }],
        [clean,data => { delete data.field.off_target; }],
        [clean,data => { data.steps[0].choice = ' '; }],
        [clean,data => { data.steps[0].verified = false; }],
        [clean,data => { data.field.attempts[1].progress = 3; }],
        [clean,data => { data.field.attempts[4].progress = 4; }],
        [corrected,data => { data.field.attempts[1].progress = 2; }],
        [corrected,data => { data.field.attempts[2].progress = 2; }],
        [corrected,data => { data.steps[2].verified = true; }],
        [corrected,data => { data.field.attempts[3].kind = 'detour'; }],
        [() => journeyReport(['back','advance','advance','advance','advance','advance']),() => {}],
        [() => journeyReport(['detour','advance','back','advance','advance','advance','advance']),() => {}],
        [() => journeyReport(['advance','advance','advance','advance','advance','miss']),() => {}],
        [() => journeyReport(Array(5).fill('advance'),[0]),data => { data.field.first_pass = true; }],
        [corrected,data => { data.field.recovered = false; }],
    ];
    for (const [create,change] of cases) {
        const response = create();
        change(response);
        const panel = await setup({onRun:() => response});
        await panel.scene('journey');
        await panel.send();
        const lines = panel.elements.chat.children.at(-1).children.map(child => child.textContent);
        assert.equal(lines[0],'Маршрут не подтверждён');
        assert.equal(panel.elements.state.textContent,lines[0]);
        assert.doesNotMatch(lines.join(' '),/С первой попытки|С исправлением|С отклонением/);
    }
});

test('Tabrin resolves one spoken ordinal correction with or without commas', async () => {
    for (const phrase of ['второй, нет, первый','второй нет первый','Второй вариант, нет первый вариант.']) {
        const panel = await setup({
            tabrinSpeech:true,onAvailability:() => ({available:true}),
            onRun:body => body.token ? report : {...question,choices:[{name:'Рабочее окно'},{name:'Запасное окно'}]},
        });
        panel.mode('command');
        chooseLocalSpeech(panel);
        await settle();
        panel.type('Исходная команда');
        await panel.send();
        const speech = panel.mic();
        speech.result('второй',false,{session:'correction',seq:1});
        assert.equal(panel.calls.length,1);
        speech.result(phrase,true,{session:'correction',seq:2});
        speech.result(phrase,true,{session:'correction',seq:3});
        await settle();
        assert.equal(panel.calls.length,2);
        assert.deepEqual(panel.calls.at(-1),['run',{token:'question-token',answer:'#1'}]);
    }
});

test('spoken choice preserves exact unique labels and leaves duplicate, ambiguous and unrestricted speech unchanged', async () => {
    const choices = [{name:'Рабочее окно'},{name:'Запасное окно'}];
    const correction = 'второй нет первый';
    const cases = [
        [choices,'Запасное окно','#2'],
        [[{name:'Рабочее окно'},{name:'Другое окно'},{name:correction}],correction,'#3'],
        [[...choices,{name:'Запасное окно'}],'Запасное окно','Запасное окно'],
        [[{name:'Второй'},{name:'второй'}],'второй','второй'],
        [choices,'покажи второй нет первый','покажи второй нет первый'],
        [choices,'второй или первый','второй или первый'],
        [choices,'третий нет первый','третий нет первый'],
        [choices,'первый нет первый','первый нет первый'],
        [choices,'второй нет первый нет второй','второй нет первый нет второй'],
        [[],correction,correction],
    ];
    for (const [options,phrase,answer] of cases) {
        const panel = await setup({onRun:body => body.token ? report : {...question,choices:options}});
        panel.mode('command');
        panel.type('Исходная команда');
        await panel.send();
        panel.mic().result(phrase,true);
        await settle();
        assert.equal(panel.calls.length,2);
        assert.deepEqual(panel.calls.at(-1),['run',{token:'question-token',answer}]);
    }
});

test('ordinal correction does not rewrite a typed reply or a new spoken command', async () => {
    const phrase = 'второй нет первый';
    const panel = await setup({onRun:body => body.token ? report : {
        ...question,choices:[{name:'Рабочее окно'},{name:'Запасное окно'}],
    }});
    panel.type('Исходная команда');
    await panel.send();
    panel.type(phrase);
    await panel.send();
    assert.deepEqual(panel.calls.at(-1),['run',{token:'question-token',answer:phrase}]);

    panel.mode('command');
    panel.mic().result(phrase,true);
    await settle();
    assert.equal(panel.calls.length,3);
    assert.equal(panel.calls.at(-1)[1].goal,phrase);
    assert.equal(Object.hasOwn(panel.calls.at(-1)[1],'token'),false);
});

test('task metrics match one trace across clarification, review and approval or refusal', async () => {
    const taskId = '0123456789abcdef01234567';
    const initial = {
        ...question,task_id:taskId,attempt:1,total_ms:100,task_ms:100,user_wait_ms:0,
        calls:[{ms:30,tokens:3},{ms:45,tokens:5}],tokens:8,task_calls:2,task_tokens:8,
    };
    const afterChoice = {
        ...review,task_id:taskId,attempt:2,total_ms:200,task_ms:300,user_wait_ms:800,
        calls:[{ms:90,tokens:17}],tokens:17,task_calls:3,task_tokens:25,
    };
    for (const approve of [true,false]) {
        const terminal = approve
            ? {...report,scene:'agent',verified:true,task_id:taskId,attempt:3,total_ms:150,
                task_ms:450,user_wait_ms:1100,task_calls:3,task_tokens:25,
                first_action_ms:42,planner_calls:0,decision_calls:0,dexter_calls:1}
            : {cancelled:true,task_id:taskId,attempt:2,task_ms:300,user_wait_ms:1100,task_calls:3,task_tokens:25};
        const panel = await setup({
            cryptoApi:fakeCrypto(),
            onRun:body => body.token === 'review-token' ? terminal : body.token === 'question-token' ? afterChoice : initial,
        });
        const {elements} = panel;
        const totals = () => ['task_ms','user_wait_ms','task_calls','task_tokens'].map(id => elements[id].textContent);
        panel.type('Исходная команда');
        await panel.send();
        assert.equal(elements.taskTrace.textContent,'Попытка 1 · Задача '+taskId);
        assert.deepEqual(totals(),['0,10 с','0,00 с','2','8']);
        assert.equal(elements.calls.textContent,2);

        panel.type('Первый вариант');
        await panel.send();
        assert.deepEqual(panel.calls[1],['run',{token:'question-token',answer:'Первый вариант'}]);
        assert.equal(elements.taskTrace.textContent,'Попытка 2 · Задача '+taskId);
        assert.deepEqual(totals(),['0,30 с','0,80 с','3','25']);
        assert.equal(elements.calls.textContent,1);

        const action = panel.approvals()[0].children[approve ? 0 : 1];
        action.onclick();
        action.onclick();
        await settle();
        assert.deepEqual(panel.calls[2],['run',{token:'review-token',approve}]);
        assert.equal(panel.calls.length,3);
        assert.equal(panel.approvals().length,0);
        const keys = panel.headers.map(header => header['X-Tabrin-Run']);
        assert.match(keys[0],/^[a-f0-9]{32}$/);
        assert.deepEqual(keys,[keys[0],keys[0],keys[0]]);
        assert.equal(elements.taskTrace.textContent,'Попытка '+(approve ? 3 : 2)+' · Задача '+taskId);
        assert.equal(elements.state.textContent,approve ? 'Выполнено' : 'Отменено');
        assert.deepEqual(totals(),[approve ? '0,45 с' : '0,30 с','1,10 с','3','25']);
        if (approve) {
            assert.equal(elements.first_action_ms.textContent,'42 мс');
            assert.equal(elements.calls.textContent,0);
            assert.match(elements.roleMetrics.children.at(-1).textContent,/Стоимость · нет данных/);
        }
    }
});

test('same-tab reconnect replays no run, ignores duplicate events and continues from the last cursor', async () => {
    let finish, polls = 0;
    const panel = await setup({
        cryptoApi:fakeCrypto(),
        onRun:() => new Promise(resolve => { finish = resolve; }),
        onProgress:() => {
            polls++;
            if (polls === 1) return {state:'running',events:[
                {seq:1,event:'input',attempt:1,step_id:1},{seq:2,event:'prediction',attempt:1},
            ]};
            if (polls === 2) throw Error('Сеть временно недоступна');
            if (polls === 3) return {state:'running',events:[{seq:2,event:'stop',attempt:1}]};
            return {state:'running',events:[{seq:3,event:'effect',attempt:1,step_id:1}]};
        },
    });
    panel.type('Исходная команда');
    const running = panel.send();
    try {
        await panel.tick();
        const bubble = panel.elements.chat.children.at(-1);
        assert.match(bubble.textContent,/Dexter наводит курсор[\s\S]*Ввод отправлен/);
        panel.windowEvents.offline();
        await panel.tick();
        panel.windowEvents.online();
        await panel.tick();
        assert.match(bubble.textContent,/Dexter наводит курсор/);
        assert.doesNotMatch(bubble.textContent,/Останавливаем задачу/);
        await panel.tick();
        assert.match(bubble.textContent,/Проверка результата завершена · шаг 1/);
        assert.deepEqual(panel.calls.map(([action,body]) => [action,body.after]),[
            ['run',undefined],['progress',0],['progress',2],['progress',2],['progress',2],
        ]);
        assert.ok(panel.headers.every(header => header['X-Tabrin-Run'] === panel.headers[0]['X-Tabrin-Run']));
    } finally {
        finish(report);
        await running;
    }
});

const discardedTaskId = '0123456789abcdef01234567';
const waitingTaskMetrics = {task_id:discardedTaskId,attempt:2,task_ms:300,user_wait_ms:800,task_calls:3,task_tokens:25};
const discardedTaskMetrics = {...waitingTaskMetrics,ok:true,cancelled:true,user_wait_ms:1700};

test('Escape on review and spoken stop on clarification show the final discarded task totals', async () => {
    for (const [response,token,voice] of [[review,'review-token',false],[question,'question-token',true]]) {
        const panel = await setup({
            onRun:() => ({...response,...waitingTaskMetrics}),
            onDiscard:() => discardedTaskMetrics,
        });
        panel.mode('command');
        panel.type('Исходная команда');
        await panel.send();
        const {elements} = panel;
        const oldAction = panel.approvals()[0].children[0];
        assert.equal(elements.user_wait_ms.textContent,'0,80 с');
        if (voice) panel.mic().result('стоп.',true);
        else panel.escape();
        panel.escape();
        oldAction.onclick();
        await settle();
        assert.equal(elements.state.textContent,'Отменено');
        assert.equal(panel.approvals().length,0);
        assert.equal(panel.calls.length,2);
        assert.deepEqual(panel.calls.at(-1),['discard',{token}]);
        assert.equal(elements.taskTrace.textContent,'Попытка 2 · Задача '+discardedTaskId);
        assert.deepEqual(['task_ms','user_wait_ms','task_calls','task_tokens'].map(id => elements[id].textContent),[
            '0,30 с','1,70 с','3','25',
        ]);
    }
});

test('legacy, missing and unrelated discard details leave the existing task metrics intact', async () => {
    for (const [metrics,discardResponse] of [
        [waitingTaskMetrics,{ok:true}],
        [waitingTaskMetrics,{...discardedTaskMetrics,task_id:undefined}],
        [waitingTaskMetrics,{...discardedTaskMetrics,task_id:'other-task'}],
        [{...waitingTaskMetrics,task_id:undefined},discardedTaskMetrics],
    ]) {
        const panel = await setup({onRun:() => ({...review,...metrics}),onDiscard:() => discardResponse});
        panel.type('Исходная команда');
        await panel.send();
        panel.escape();
        await settle();
        assert.equal(panel.elements.state.textContent,'Отменено');
        assert.equal(panel.elements.user_wait_ms.textContent,'0,80 с');
        assert.equal(panel.elements.taskTrace.textContent,'Попытка 2'+(metrics.task_id ? ' · Задача '+metrics.task_id : ''));
    }
});

test('discard arriving once the next run starts cannot overwrite or briefly update that run’s metrics', async () => {
    for (const escapeFirst of [true,false]) {
        let finishDiscard, finishNext;
        const nextId = 'fedcba9876543210fedcba98';
        const panel = await setup({
            onRun:body => body.goal === 'Исходная команда'
                ? {...review,...waitingTaskMetrics}
                : new Promise(resolve => { finishNext = resolve; }),
            onDiscard:() => new Promise(resolve => { finishDiscard = resolve; }),
        });
        panel.type('Исходная команда');
        await panel.send();
        if (escapeFirst) panel.escape();
        panel.type('Следующая команда');
        const running = panel.send();
        await settle();
        try {
            assert.deepEqual(panel.calls.map(([action]) => action),['run','discard']);
            finishDiscard(discardedTaskMetrics);
            await settle();
            assert.deepEqual(panel.calls.map(([action]) => action),['run','discard','run']);
            assert.equal(panel.elements.user_wait_ms.textContent,'0,80 с');
        } finally {
            finishDiscard(discardedTaskMetrics);
            await settle();
            finishNext({...report,task_id:nextId,attempt:1,task_ms:400,task_calls:1,task_tokens:6,user_wait_ms:0});
            await running;
        }
        assert.equal(panel.elements.taskTrace.textContent,'Попытка 1 · Задача '+nextId);
        assert.equal(panel.elements.user_wait_ms.textContent,'0,00 с');
    }
});

test('a late review on a stopped run is discarded and its cancellation updates that run’s totals', async () => {
    let finish;
    const panel = await setup({
        onRun:() => new Promise(resolve => { finish = resolve; }),
        onDiscard:() => discardedTaskMetrics,
    });
    panel.type('Исходная команда');
    const running = panel.send();
    await settle();
    panel.escape();
    finish({...review,...waitingTaskMetrics});
    await running;
    await settle();
    assert.deepEqual(panel.calls.map(([action]) => action),['run','stop','discard']);
    assert.equal(panel.approvals().length,0);
    assert.equal(panel.elements.state.textContent,'Остановлено');
    assert.equal(panel.elements.user_wait_ms.textContent,'1,70 с');
});

test('late discard failure never puts the previous token warning on a new run', async () => {
    for (const escapeFirst of [true,false]) {
        let failDiscard;
        const panel = await setup({
            onRun:body => body.goal === 'Исходная команда' ? review : report,
            onDiscard:() => new Promise((_,reject) => { failDiscard = reject; }),
        });
        panel.type('Исходная команда');
        await panel.send();
        if (escapeFirst) panel.escape();
        panel.type('Следующая команда');
        const nextRun = panel.send();
        await settle();
        failDiscard(new Error('Discard unavailable'));
        await nextRun;
        assert.deepEqual(panel.calls.map(([action]) => action),['run','discard','run']);
        assert.equal(panel.elements.discardNotice.textContent,'');
    }
});

test('discard failure warns on the owning run and the next run clears the warning', async () => {
    const panel = await setup({
        onRun:body => body.goal === 'Исходная команда' ? question : report,
        onDiscard:() => { throw new Error('Discard unavailable'); },
    });
    panel.type('Исходная команда');
    await panel.send();
    panel.escape();
    await settle();
    assert.equal(panel.elements.discardNotice.textContent,'Сервер не подтвердил отзыв разрешения.');
    panel.type('Следующая команда');
    await panel.send();
    assert.equal(panel.elements.discardNotice.textContent,'');
});

test('UIA select shows the control and verification without revealing the selected value', async () => {
    const panel = await setup({
        onRun:() => ({
            ...report,scene:'agent',engine:'uia',
            steps:[
                {action:'select',source:'uia_select',label:'Часовой пояс',value:'PRIVATE-VALUE',ms:32,changed:true,verified:true},
                {action:'select',source:'uia_select',label:'Язык',text:'PRIVATE-TEXT',ms:10,changed:false,verified:true},
                {action:'select',source:'uia_select',label:'Валюта',selected:'PRIVATE-SELECTED',ms:9,verified:false},
                {action:'click',source:'uia_fallback',label:'Готово',ms:3,verified:true},
            ],
        }),
    });
    panel.type('Выбери настройки');
    await panel.send();
    const reply = panel.elements.chat.children.at(-1);
    const entries = reply.children.filter(child => child.className === 'entry');
    assert.deepEqual(entries.map(row => [row.textContent,row.children[0].textContent]),[
        ['Выбор · Часовой пояс','UIA · ✓ 32 мс'],
        ['Уже выбрано · Язык','UIA · ✓ 10 мс'],
        ['Выбор · Валюта','UIA · 9 мс'],
        ['Нажатие · Готово','UIA · ✓ 3 мс'],
    ]);
    const visibleText = element => [element.textContent,...element.children.map(visibleText)].join(' ');
    assert.doesNotMatch(visibleText(reply),/PRIVATE-|Кнопка/);
});
