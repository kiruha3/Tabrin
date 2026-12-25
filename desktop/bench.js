'use strict';
const field = document.getElementById('field');
const statusText = document.getElementById('state');
const metrics = document.getElementById('metrics');
const log = document.getElementById('log');
const slots = [[.79,.24],[.24,.74],[.17,.23],[.83,.77]];
let tiles;
const tasks = {
    canvas:['Кнопки на Canvas','Нажимайте цифры по возрастанию. При перезапуске они меняются местами.','Первое нажатие','Вся серия','Верных нажатий','Промахи'],
    stream:['Смена позиции','Дождитесь, пока кнопка START переместится, и нажмите её на новом месте.','Смена позиции','До нажатия','После смены','Промахи'],
    buttons:['Кнопки по порядку','Нажимайте от меньшего номера к большему. Ошибка завершит попытку.','Первое нажатие','Вся серия','Верных нажатий','Промахи'],
    slider:['Настройка ползунка','Перетащите зелёную ручку к оранжевой отметке и отпустите. Допуск ±1.','Захват ручки','Вся попытка','Значение','Отклонение'],
    path:['Ведение по дорожке','Зажмите зелёный маркер и ведите его по дорожке до оранжевого круга.','Захват маркера','Вся попытка','Внутри дорожки','Выходы за край']
};
const modeParam = new URLSearchParams(location.search).get('mode');
const source = new URLSearchParams(location.search).get('source');
let mode = Object.hasOwn(tasks, modeParam) ? modeParam : 'buttons';
const sliderGoal = 76;
const radius = 23;
const tolerance = 21;
let result, started, svg, dragId = null, last, crossed, width, height, samples, lastSample, moveTimer;
const now = () => Math.round((performance.now() - started)*10)/10;
const fmt = ms => ms == null ? '—' : ms < 1000 ? Math.round(ms)+' мс' : (ms/1000).toFixed(2).replace('.',',')+' с';
const percent = n => Math.round(n*10)/10+' %';
const clamp = (x,lo,hi) => Math.min(hi,Math.max(lo,x));
function shape(type,attrs) {
    const item = document.createElementNS('http://www.w3.org/2000/svg',type);
    for (const [k,v] of Object.entries(attrs)) item.setAttribute(k,v);
    svg.append(item);
    return item;
}
function status(text,bad=false) {
    statusText.textContent = text;
    statusText.parentElement.classList.toggle('bad',bad);
}
function report() {
    const values = [fmt(result.first_ms),fmt(result.total_ms)];
    if (mode === 'stream') values.splice(0,2,fmt(result.moved_ms),fmt(result.total_ms),fmt(result.reaction_ms),result.misses);
    if (mode === 'buttons' || mode === 'canvas') values.push(result.order.length+' из 4', result.misses);
    if (mode === 'slider') values.push(result.value+' / 100',result.error == null ? '—' : result.error);
    if (mode === 'path') values.push(result.inside_pct == null ? '—' : percent(result.inside_pct),result.exits);
    metrics.querySelectorAll('dd').forEach((el,i) => {el.textContent = values[i]});
    field.dataset.result = JSON.stringify(result);
}
function finish(success,message) {
    clearTimeout(moveTimer);
    result.ok = success;
    result.total_ms = now();
    status(message,!success);
    report();
}
function drawStream() {
    const button = document.createElement('button');
    button.className = 'goal';
    button.textContent = 'START';
    field.append(button);
    log.textContent = 'Ждём перемещения';
    moveTimer = setTimeout(() => {
        button.classList.add('moved');
        result.moved_ms = now();
        status('Кнопка переместилась');
        log.textContent = 'Нажмите START';
        report();
    },450);
}
function pressStream(event) {
    const button = event.target.closest('.goal.moved');
    result.attempts.push({x:event.clientX,y:event.clientY,ms:result.first_ms});
    if (result.moved_ms != null) result.reaction_ms = Math.round((result.first_ms-result.moved_ms)*10)/10;
    if (!button) {
        result.misses++;
        log.textContent = 'Нажмите R для новой попытки';
        return finish(false,result.moved_ms == null ? 'Слишком рано' : 'Промах');
    }
    button.classList.add('done');
    log.textContent = 'START нажат на новом месте';
    finish(true,'Цель нажата');
}
function drawButtons() {
    result.order = [];
    result.intervals_ms = [];
    slots.forEach(([x,y],i) => {
        const button = document.createElement('button');
        button.className = 'goal';
        button.style.left = x*100+'%';
        button.style.top = y*100+'%';
        button.textContent = String(i+1);
        field.append(button);
    });
    log.textContent = 'Ждём первое нажатие';
}
function drawCanvas() {
    result.order = [];
    result.intervals_ms = [];
    const canvas = document.createElement('canvas');
    const scale = window.devicePixelRatio || 1;
    canvas.width = width*scale;
    canvas.height = height*scale;
    canvas.style.width = '100%';
    canvas.style.height = '100%';
    field.append(canvas);
    const ctx = canvas.getContext('2d');
    ctx.scale(scale,scale);
    const places = [[.23,.26],[.77,.26],[.23,.74],[.77,.74]];
    const w = Math.min(196,width*.28), h = Math.min(120,height*.31);
    tiles = Array.from({length:4},(_,i) => {
        const [cx,cy] = places.splice(Math.floor(Math.random()*places.length),1)[0];
        const x = width*(cx+.1*(Math.random()-.5)), y = height*(cy+.06*(Math.random()-.5));
        const number = i+1;
        function paint(done) {
            ctx.beginPath();
            ctx.roundRect(x-w/2,y-h/2,w,h,16);
            ctx.fillStyle = done ? '#d9f4e7' : '#10594d';
            ctx.fill();
            ctx.fillStyle = done ? '#10594d' : '#ffffff';
            ctx.font = 'bold '+Math.floor(h*.62)+'px system-ui';
            ctx.textAlign = 'center';
            ctx.textBaseline = 'middle';
            ctx.fillText(String(number),x,y-h*.035);
            if (done) {
                ctx.font = 'bold 20px system-ui';
                ctx.fillText('✓',x+w/2-20,y-h/2+19);
            }
        }
        paint(false);
        return {number,paint,hit:(px,py)=> Math.abs(px-x)<w/2 && Math.abs(py-y)<h/2};
    });
    log.textContent = 'Ждём первое нажатие';
}
function press(event) {
    const button = event.target.closest('.goal');
    const tile = mode === 'canvas' && tiles.find(t => t.hit(event.offsetX,event.offsetY));
    const number = button ? Number(button.textContent) : tile ? tile.number : null;
    result.attempts.push({button:number,ms:now()});
    if (number !== result.order.length+1) {
        result.misses++;
        log.textContent = 'Ожидалась кнопка '+(result.order.length+1);
        return finish(false,number ? 'Нарушен порядок' : 'Промах');
    }
    const previous = result.attempts.at(-2);
    if (previous) result.intervals_ms.push(Math.round((result.attempts.at(-1).ms-previous.ms)*10)/10);
    result.order.push(number);
    if (tile) tile.paint(true);
    else {
        button.classList.add('done');
        button.setAttribute('aria-label','Нажато '+number);
    }
    log.textContent = result.order.join(' → ');
    if (number === 4) return finish(true,'Серия пройдена');
    status('Принято '+number);
    report();
}
const startX = () => Math.round(width*.12);
const endX = () => width-startX();
const sliderX = value => startX()+(endX()-startX())*value/100;
function pathY(x) {
    const t = (x-startX())/(endX()-startX());
    return height*(.5-.235*Math.sin(2*Math.PI*t));
}
function drawMotion() {
    const y = height/2;
    const a = startX(), b = endX();
    if (mode === 'slider') {
        result.value = 15;
        result.goal = sliderGoal;
        const goal = sliderX(sliderGoal);
        shape('line',{x1:a,y1:y,x2:b,y2:y,stroke:'#b7d5cb','stroke-width':12,'stroke-linecap':'round'});
        for (let k=0;k<=100;k+=10) {
            const x = sliderX(k);
            shape('line',{x1:x,y1:y+18,x2:x,y2:y+24,stroke:'#89a9a0','stroke-width':2});
            if (width>550 || !(k%20)) shape('text',{x,y:y+50,'text-anchor':'middle'}).textContent = k;
        }
        shape('line',{x1:goal,y1:y-34,x2:goal,y2:y+12,stroke:'#e87524','stroke-width':5});
        shape('text',{x:goal,y:y-52,'text-anchor':'middle'}).textContent = 'Цель '+sliderGoal;
        shape('circle',{id:'handle',cx:sliderX(result.value),cy:y,r:radius,fill:'#107964'});
        log.textContent = 'Потяните ручку вправо';
    } else {
        result.exits = 0;
        result.travel_px = 0;
        result.inside_px = 0;
        result.coverage_pct = 0;
        const points = [];
        for (let x=a;x<=b;x++) points.push(x+','+pathY(x));
        for (const [color,size] of [['#c3e5db',tolerance*2],['#408c81',3]]) {
            shape('polyline',{points:points.join(' '),fill:'none',stroke:color,'stroke-width':size,'stroke-linecap':'round'});
        }
        shape('circle',{cx:b,cy:y,r:radius,fill:'#e87524'});
        shape('circle',{id:'handle',cx:a,cy:y,r:radius,fill:'#107964'});
        shape('polyline',{id:'trail',fill:'none',stroke:'#153d77','stroke-width':3,'stroke-linecap':'round'});
        log.textContent = 'От старта к финишу слева направо';
    }
}
function sample(point) {
    if (mode === 'slider') {
        result.value = clamp(Math.round(100*(point.x-startX())/(endX()-startX())),0,100);
        result.error = Math.abs(result.value-sliderGoal);
        document.getElementById('handle').setAttribute('cx',sliderX(result.value));
        return;
    }
    const dist = Math.hypot(point.x-last.x,point.y-last.y);
    if (!dist) return;
    const count = Math.ceil(dist);
    for (let i=1;i<=count;i++) {
        const x = last.x+(point.x-last.x)*i/count;
        const y = last.y+(point.y-last.y)*i/count;
        const dx = x-clamp(x,startX(),endX());
        const t = (x-dx-startX())/(endX()-startX());
        const slope = -.235*height*2*Math.PI*Math.cos(2*Math.PI*t)/(endX()-startX());
        const outside = Math.hypot(dx,(y-pathY(x-dx))/Math.hypot(1,slope))>tolerance;
        if (outside && !crossed) result.exits++;
        crossed = outside;
        if (!outside) {
            result.inside_px += dist/count;
            samples.add(clamp(Math.round(x),startX(),endX()));
        }
    }
    result.travel_px += dist;
    result.inside_pct = result.travel_px ? Math.min(100,100*result.inside_px/result.travel_px) : 0;
    result.coverage_pct = 100*samples.size/(endX()-startX()+1);
    last = point;
    const trail = document.getElementById('trail');
    const p = svg.createSVGPoint();
    p.x = point.x;
    p.y = point.y;
    trail.points.appendItem(p);
}
function local(event) {
    const rect = svg.getBoundingClientRect();
    return {x:event.clientX-rect.left,y:event.clientY-rect.top};
}
function down(event) {
    if (!event.isTrusted || !event.isPrimary || result.ok !== null || dragId !== null) return;
    result.first_ms ??= now();
    if (event.button !== 0) {result.misses++; return finish(false,'Неверная кнопка мыши')}
    if (mode === 'buttons' || mode === 'canvas') return press(event);
    if (mode === 'stream') return pressStream(event);
    last = local(event);
    const x = mode === 'slider' ? sliderX(result.value) : startX();
    if (Math.hypot(last.x-x,last.y-height/2)>radius) {
        result.misses++;
        return finish(false,'Промах');
    }
    dragId = event.pointerId;
    field.setPointerCapture(dragId);
    status('Идёт движение');
    result.down_at = lastSample = event.timeStamp;
    if (mode === 'path') {
        samples.add(clamp(Math.round(last.x),startX(),endX()));
        document.getElementById('trail').setAttribute('points',last.x+','+last.y);
    }
    report();
}
function move(event) {
    if (!event.isTrusted || dragId !== event.pointerId || result.ok !== null) return;
    const items = event.getCoalescedEvents?.();
    for (const e of items?.length ? items : [event]) {
        sample(local(e));
        result.events++;
        result.max_gap_ms = Math.max(result.max_gap_ms,Math.round(e.timeStamp-lastSample));
        lastSample = e.timeStamp;
    }
    report();
}
function up(event) {
    if (!event.isTrusted || dragId !== event.pointerId || result.ok !== null) return;
    move(event);
    result.drag_ms = Math.round((event.timeStamp-result.down_at)*10)/10;
    delete result.down_at;
    dragId = null;
    if (mode === 'slider') {
        const hit = result.error <= 1;
        log.textContent = 'Цель '+sliderGoal+' · получено '+result.value;
        finish(hit,hit ? 'Значение принято' : 'Вне допуска');
    } else {
        const end = Math.hypot(last.x-endX(),last.y-height/2)<=radius;
        const ok = end && result.coverage_pct>=95 && result.inside_pct>=95;
        log.textContent = 'Покрытие '+percent(result.coverage_pct)+' · '+result.events+' событий';
        finish(ok,ok ? 'Дорожка пройдена' : 'Маршрут не пройден');
    }
}
function cancel() {
    if (dragId !== null) {
        dragId = null;
        finish(false,'Движение прервано');
    }
}
function reset(next=mode) {
    clearTimeout(moveTimer);
    cancel();
    mode = next;
    result = {mode,ok:null,first_ms:null,total_ms:null,misses:0,attempts:[],events:0,max_gap_ms:0};
    dragId = null;
    crossed = false;
    samples = new Set();
    document.querySelectorAll('[data-test]').forEach(el => el.setAttribute('aria-pressed',String(el.dataset.test === mode)));
    const [heading,hint,...labels] = tasks[mode];
    const variant = source === 'static' ? 'Один снимок' : source === 'stream' ? 'Поток кадров' : '';
    document.querySelector('h1').textContent = mode === 'stream' && variant ? heading+' · '+variant : heading;
    document.getElementById('guide').textContent = hint;
    metrics.replaceChildren(...labels.map(label => {
        const item = document.createElement('div');
        const dt = document.createElement('dt');
        dt.textContent = label;
        item.append(dt,document.createElement('dd'));
        return item;
    }));
    status('Готово к старту');
    field.replaceChildren();
    field.dataset.mode = mode;
    width = field.clientWidth;
    height = field.clientHeight;
    svg = document.createElementNS('http://www.w3.org/2000/svg','svg');
    svg.setAttribute('aria-hidden','true');
    field.append(svg);
    if (mode === 'buttons') drawButtons();
    else if (mode === 'canvas') drawCanvas();
    else if (mode === 'stream') drawStream();
    else drawMotion();
    report();
    started = performance.now();
}
field.addEventListener('pointerdown',down);
field.addEventListener('pointermove',move);
field.addEventListener('pointerup',up);
field.addEventListener('pointercancel',cancel);
field.addEventListener('lostpointercapture',cancel);
field.addEventListener('contextmenu',e=>e.preventDefault());
window.addEventListener('blur',cancel);
document.querySelectorAll('[data-test]').forEach(button=>button.onclick=()=>reset(button.dataset.test));
document.getElementById('reset').onclick=()=>reset();
window.addEventListener('keydown',e=>{if(e.code==='KeyR' && !e.repeat && !e.ctrlKey && !e.metaKey && !e.altKey)reset()});
new ResizeObserver(()=>{
    if (field.clientWidth!==width || field.clientHeight!==height) reset();
}).observe(field);
reset();
