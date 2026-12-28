'use strict';
const field = document.getElementById('field');
const statusText = document.getElementById('state');
const metrics = document.getElementById('metrics');
const log = document.getElementById('log');
const slots = [[.79,.24],[.24,.74],[.17,.23],[.83,.77]];
let tiles;
const tasks = {
    moving:['Движущиеся кнопки','Нажимайте кнопки по возрастанию.','Первое нажатие','Вся серия','Верных нажатий','Промахи'],
    canvas:['Кнопки на Canvas','Нажимайте цифры по возрастанию. При перезапуске они меняются местами.','Первое нажатие','Вся серия','Верных нажатий','Промахи'],
    stream:['Смена позиции','Дождитесь, пока кнопка START переместится, и нажмите её на новом месте.','Смена позиции','До нажатия','После смены','Промахи'],
    buttons:['Кнопки по порядку','Нажимайте от меньшего номера к большему. Ошибка завершит попытку.','Первое нажатие','Вся серия','Верных нажатий','Промахи'],
    slider:['Настройка ползунка','Перетащите зелёную ручку к оранжевой отметке и отпустите. Допуск ±1.','Захват ручки','Вся попытка','Значение','Отклонение'],
    path:['Ведение по дорожке','Зажмите зелёный маркер и ведите его по дорожке до оранжевого круга.','Захват маркера','Вся попытка','Внутри дорожки','Выходы за край']
};
const params = new URLSearchParams(location.search);
const modeParam = params.get('mode');
const countPicker = document.getElementById('count');
const radiusPicker = document.getElementById('radius');
const requestedRadius = params.get('radius');
if (['28','36','66'].includes(requestedRadius)) radiusPicker.value = requestedRadius;
const requestedCount = params.get('count');
if (['4','6','8','12'].includes(requestedCount)) countPicker.value = requestedCount;
const source = params.get('source');
const seedParam = params.get('seed');
const seed = /^\d{1,10}$/.test(seedParam) && Number(seedParam) <= 2147483647 ? Number(seedParam) : null;
let mode = Object.hasOwn(tasks, modeParam) ? modeParam : 'buttons';
let sliderGoal, pathAmplitude;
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
    if (['buttons','canvas','moving'].includes(mode)) values.push(result.order.length+' из '+(result.target_count || 4), result.misses);
    if (mode === 'slider') values.push(result.value+' / 100',result.error == null ? '—' : result.error);
    if (mode === 'path') values.push(result.inside_pct == null ? '—' : percent(result.inside_pct),result.exits);
    metrics.querySelectorAll('dd').forEach((el,i) => {el.textContent = values[i]});
    field.dataset.result = JSON.stringify(result);
}
function finish(success,message) {
    clearTimeout(moveTimer);
    cancelAnimationFrame(animation);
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
function sceneRandom() {
    if (seed === null) return Math.random;
    let state = seed;
    return () => {
        state = (state+0x6d2b79f5)|0;
        let mixed = Math.imul(state^(state>>>15),state|1);
        mixed ^= mixed+Math.imul(mixed^(mixed>>>7),mixed|61);
        return ((mixed^(mixed>>>14))>>>0)/4294967296;
    };
}
function drawButtons(random) {
    result.order = [];
    result.intervals_ms = [];
    const places = [...slots];
    slots.forEach((slot,i) => {
        const [x,y] = seed === null ? slot : places.splice(Math.floor(random()*places.length),1)[0];
        const button = document.createElement('button');
        button.className = 'goal';
        button.style.left = x*100+'%';
        button.style.top = y*100+'%';
        button.textContent = String(i+1);
        field.append(button);
    });
    log.textContent = 'Ждём первое нажатие';
}
let animation;
function drawMoving() {
    const canvas = document.createElement('canvas');
    const scale = window.devicePixelRatio || 1;
    canvas.width = width*scale;
    canvas.height = height*scale;
    canvas.style.cssText = 'display:block;width:100%;height:100%';
    field.append(canvas);
    const ctx = canvas.getContext('2d');
    ctx.scale(scale,scale);
    result.target_count = Number(countPicker.value);
    const sizes = Array.from({length:result.target_count},(_,index)=>{
        const cols = index+1, rows = Math.ceil(result.target_count/cols);
        const cellWidth = width/cols, cellHeight = height/rows;
        return {cols,rows,cellWidth,cellHeight,side:Math.min(cellWidth,cellHeight)};
    });
    const grid = sizes.reduce((a,b)=>a.side>=b.side ? a : b);
    const radius = Math.max(1,Math.min(Number(radiusPicker.value),Math.floor(grid.side/2)-4));
    const inset = radius+4;
    const balls = [];
    result.order = [];
    result.intervals_ms = [];
    result.diameter_px = radius*2;
    result.run_id = crypto.randomUUID();
    for (let number=1;number<=result.target_count;number++) {
        const angle = Math.random()*2*Math.PI;
        const speed = 64+Math.random()*48;
        let best;
        for (let i=0;i<80;i++) {
            const x = inset+Math.random()*(width-2*inset);
            const y = inset+Math.random()*(height-2*inset);
            const gap = Math.min(...balls.map(b=>Math.hypot(x-b.x,y-b.y)));
            if (!best || gap>best.gap) best = {x,y,gap};
            if (gap>Math.max(2*inset,Math.min(width,height)*.32)) break;
        }
        balls.push({...best,number,speed,vx:speed*Math.cos(angle),vy:speed*Math.sin(angle)});
    }
    if (balls.some(ball=>ball.gap<2*inset)) {
        const cells = Array.from({length:grid.cols*grid.rows},(_,i)=>i);
        for (const ball of balls) {
            const [cell] = cells.splice(Math.floor(Math.random()*cells.length),1);
            ball.x = (cell%grid.cols)*grid.cellWidth+inset+Math.random()*(grid.cellWidth-2*inset);
            ball.y = Math.floor(cell/grid.cols)*grid.cellHeight+inset+Math.random()*(grid.cellHeight-2*inset);
        }
    }
    function step(dt) {
        for (const b of balls) {
            const x = b.x+b.vx*dt, y = b.y+b.vy*dt;
            if (x<inset || x>width-inset) b.vx *= -1;
            if (y<inset || y>height-inset) b.vy *= -1;
            b.x = clamp(x,inset,width-inset);
            b.y = clamp(y,inset,height-inset);
        }
        for (let pass=0;pass<8;pass++) {
            if (!resolveContacts()) break;
        }
    }
    function resolveContacts() {
        let touching = false;
        for (let i=0;i<balls.length;i++) {
            const a = balls[i];
            for (let j=i+1;j<balls.length;j++) {
                const b = balls[j];
                const dx = a.x-b.x, dy = a.y-b.y;
                const d = Math.hypot(dx,dy);
                const overlap = 2*inset-d;
                if (overlap<=.01) continue;
                touching = true;
                const nx = d ? dx/d : 1, ny = d ? dy/d : 0;
                a.x = clamp(a.x+nx*overlap/2,inset,width-inset);
                a.y = clamp(a.y+ny*overlap/2,inset,height-inset);
                b.x = clamp(b.x-nx*overlap/2,inset,width-inset);
                b.y = clamp(b.y-ny*overlap/2,inset,height-inset);
                const approach = (a.vx-b.vx)*nx+(a.vy-b.vy)*ny;
                if (approach>=0) continue;
                a.vx -= approach*nx;
                a.vy -= approach*ny;
                b.vx += approach*nx;
                b.vy += approach*ny;
                for (const ball of [a,b]) {
                    const angle = Math.atan2(ball.vy,ball.vx);
                    ball.vx = ball.speed*Math.cos(angle);
                    ball.vy = ball.speed*Math.sin(angle);
                }
            }
        }
        return touching;
    }
    function paint() {
        ctx.clearRect(0,0,width,height);
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.font = 'bold '+Math.round(radius*1.04)+'px system-ui';
        for (const b of balls) {
            const attempt = result.attempts[b.number-1];
            const hit = attempt?.button===b.number;
            for (let i=3;i>=0;i--) {
                ctx.beginPath();
                ctx.arc(b.x-b.vx*i*.085,b.y-b.vy*i*.085,radius*(1-i*.13),0,2*Math.PI);
                ctx.fillStyle = i ? 'rgba(25,145,111,.09)' : attempt ? (hit ? '#d9f4e7' : '#fce5dc') : '#10594d';
                ctx.fill();
            }
            ctx.fillStyle = attempt ? (hit ? '#10594d' : '#ae3921') : '#fff';
            ctx.fillText(attempt ? (hit ? '✓' : '×') : String(b.number),b.x,b.y-radius*.04);
        }
        const latest = result.attempts.at(-1);
        if (latest && latest.button!==latest.expected && now()-latest.ms<320) {
            const {x,y} = latest;
            ctx.strokeStyle = '#d04423';
            ctx.lineWidth = 3;
            ctx.beginPath();
            ctx.moveTo(x-6,y-6);
            ctx.lineTo(x+6,y+6);
            ctx.moveTo(x-6,y+6);
            ctx.lineTo(x+6,y-6);
            ctx.stroke();
        }
    }
    let previous = performance.now();
    function frame(time) {
        let dt = Math.min(.1,Math.max(0,(time-previous)/1000));
        previous = time;
        while (dt>0) {
            const slice = Math.min(dt,.012);
            step(slice);
            dt -= slice;
        }
        paint();
        animation = requestAnimationFrame(frame);
    }
    const displayedRadius = radius===Number(radiusPicker.value) ? 'радиус '+radius+' px' : 'радиус уменьшен до '+radius+' px по размеру поля';
    document.getElementById('guide').textContent = 'По порядку от 1 до '+result.target_count+' · '+displayedRadius+' · одна попытка на кнопку';
    log.textContent = 'Диаметр '+result.diameter_px+' пкс · скорость 64–112 пкс/с';
    canvas.addEventListener('pointerdown',event=>{
        if (!event.isTrusted || !event.isPrimary || result.ok!==null || event.button!==0) return;
        const bounds = canvas.getBoundingClientRect();
        const x = (event.clientX-bounds.left)*width/bounds.width;
        const y = (event.clientY-bounds.top)*height/bounds.height;
        const distance = b => Math.hypot(x-b.x,y-b.y);
        const expected = balls[result.attempts.length];
        const hit = balls.findLast(b=>distance(b)<=radius);
        const attempt = {button:hit?.number ?? null,ms:now(),expected:expected.number,
                         x,y,distance_px:Math.round(distance(expected)*10)/10};
        result.first_ms ??= attempt.ms;
        result.attempts.push(attempt);
        if (result.attempts.length>1) result.intervals_ms.push(Math.round((attempt.ms-result.attempts.at(-2).ms)*10)/10);
        if (hit===expected) result.order.push(expected.number);
        else result.misses++;
        log.textContent = result.attempts.map(a=>a.expected+(a.expected===a.button ? ' ✓' : ' ×')).join('  ·  ');
        if (result.attempts.length===result.target_count) {
            result.completed = true;
            finish(!result.misses,'Серия завершена · '+result.order.length+' из '+result.target_count);
        } else {
            status('Следующая кнопка — '+(expected.number+1));
            report();
        }
        paint();
    });
    paint();
    animation = requestAnimationFrame(frame);
}
function drawCanvas(random) {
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
        const [cx,cy] = places.splice(Math.floor(random()*places.length),1)[0];
        const x = width*(cx+.1*(random()-.5)), y = height*(cy+.06*(random()-.5));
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
    return height*(.5-pathAmplitude*Math.sin(2*Math.PI*t));
}
function drawMotion(random) {
    const y = height/2;
    const a = startX(), b = endX();
    if (mode === 'slider') {
        result.value = 8+Math.floor(random()*22);
        sliderGoal = 60+Math.floor(random()*33);
        result.initial = result.value;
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
        pathAmplitude = (.14+.13*random())*(random()<.5 ? -1 : 1);
        result.amplitude = pathAmplitude;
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
        const slope = -pathAmplitude*height*2*Math.PI*Math.cos(2*Math.PI*t)/(endX()-startX());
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
    if (mode === 'moving') return;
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
    result.pressed_ms = now();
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
    result.released_ms = now();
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
    cancelAnimationFrame(animation);
    cancel();
    mode = next;
    result = {mode,ok:null,first_ms:null,total_ms:null,misses:0,attempts:[],events:0,max_gap_ms:0};
    if (mode !== 'moving' && seed !== null) result.seed = seed;
    dragId = null;
    crossed = false;
    samples = new Set();
    document.querySelectorAll('[data-test]').forEach(el => el.setAttribute('aria-pressed',String(el.dataset.test === mode)));
    const [heading,hint,...labels] = tasks[mode];
    const variant = source === 'static' ? 'Один снимок' : source === 'stream' ? 'Поток кадров' : '';
    document.querySelector('h1').textContent = mode === 'stream' && variant ? heading+' · '+variant : heading;
    document.getElementById('guide').textContent = mode === 'canvas' && seed !== null
        ? 'Нажимайте цифры по возрастанию.' : hint;
    metrics.replaceChildren(...labels.map(label => {
        const item = document.createElement('div');
        const dt = document.createElement('dt');
        dt.textContent = label;
        item.append(dt,document.createElement('dd'));
        return item;
    }));
    document.getElementById('count-picker').hidden = mode!=='moving';
    status(mode==='moving' ? 'Первая кнопка — 1' : 'Готово к старту');
    field.replaceChildren();
    field.dataset.mode = mode;
    width = field.clientWidth;
    height = field.clientHeight;
    svg = document.createElementNS('http://www.w3.org/2000/svg','svg');
    svg.setAttribute('aria-hidden','true');
    field.append(svg);
    const random = sceneRandom();
    if (mode === 'moving') drawMoving();
    else if (mode === 'buttons') drawButtons(random);
    else if (mode === 'canvas') drawCanvas(random);
    else if (mode === 'stream') drawStream();
    else drawMotion(random);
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
countPicker.onchange = () => reset('moving');
radiusPicker.onchange = () => reset('moving');
window.addEventListener('keydown',e=>{if(e.code==='KeyR' && !e.repeat && !e.ctrlKey && !e.metaKey && !e.altKey)reset()});
new ResizeObserver(()=>{
    if (field.clientWidth!==width || field.clientHeight!==height) reset();
}).observe(field);
reset();
