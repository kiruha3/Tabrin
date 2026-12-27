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
    setAttribute(name, value) { this.attributes[name] = value; }
    focus() {}
}

async function setup({allow = true, supported = true, startError = false, models = ['test'], onRun = () => report} = {}) {
    const elements = Object.fromEntries([...html.matchAll(/\bid="([^"]+)"/g)].map(([,id]) => [id, new Element()]));
    for (const [,id,options] of html.matchAll(/<select id="([^"]+)"[^>]*>(.*?)<\/select>/gs)) {
        const first = options.match(/<option value="([^"]+)"/);
        const selected = options.match(/<option value="([^"]+)" selected>/);
        if (first) elements[id].value = (selected || first)[1];
    }
    elements.goal.maxLength = 800;
    const calls = [], sessions = [], documentEvents = {}, windowEvents = {}, prompts = [];
    const descendants = node => [node, ...node.children.flatMap(descendants)];
    const approvals = () => descendants(elements.chat).filter(el => el.className?.split(' ').includes('approval'));
    class Speech {
        constructor() { sessions.push(this); this.aborted = 0; }
        start() { if (startError) throw new Error('device'); }
        abort() { this.aborted++; }
        result(text, isFinal) { this.onresult({results:[Object.assign([{transcript:text}],{isFinal})]}); }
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
            addEventListener:(name, fn) => { windowEvents[name] = fn; },
        },
        confirm:prompt => { prompts.push(prompt); return allow; },
        localStorage:{getItem:() => null, setItem() {}},
        Option:class {constructor(text, value) { Object.assign(this,{text,value}); }},
        fetch:async (url, opts) => {
            if (url.startsWith('/api/skydrive/models')) return {ok:true, json:async () => ({models})};
            assert.equal(opts.headers['X-Tabrin-Panel'], 'desktop');
            const action = url.split('/').pop();
            if (url === '/api/desktop/windows') return {ok:true, json:async () => [{app:'test',title:'synthetic',hwnd:42}]};
            const body = JSON.parse(opts.body);
            calls.push([action,body]);
            return {ok:true, json:async () => action === 'run' ? onRun(body) : {ok:true}};
        },
        performance, setInterval, clearInterval,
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
    return {elements,calls,sessions,prompts,approvals,mic,mode,type,send,escape,windowEvents,scene};
}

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
    assert.equal(elements.pointer.parentElement.hidden,true);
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
        planning:'batch',surface:'windows',pointer:'gesture',target_count:8,
    }]);

    elements.surface.value = 'browser';
    elements.surface.onchange();
    assert.equal(elements.pointer.parentElement.hidden,true);
    elements.planning.value = 'stream';
    elements.planning.onchange();
    panel.type(movingGoal(8));
    await panel.send();
    assert.deepEqual(panel.calls.at(-1),['run',{
        provider:'dream',model:'test',scene:'moving',mode:'batch',engine:'direct',goal:movingGoal(8),
        planning:'stream',surface:'browser',target_count:8,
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
    await panel.scene('moving');
    assert.equal(elements.goal.value,movingGoal(6));
});


test('a completed moving series with misses shows measured first and remaining results without a retry warning', async () => {
    const panel = await setup({onRun:() => ({
        ...report, scene:'moving', pointer:'gesture', ok:false, completed:true,
        input_sent:true, verified:false, error:'Не все цели достигнуты',
        steps:[120,10,35,45].map((ms,index) => ({action:'gesture',ms,verified:index % 2 === 1})),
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
    assert.match(lines[10],/Попытка 3 · цель 3 · мимо/);
    assert.match(lines[11],/Попытка 4 · цель 4 · нажата 4 · до центра цели 5 px/);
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
