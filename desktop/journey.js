'use strict';
const field = document.getElementById('field');
const asked = new URLSearchParams(location.search).get('seed');
const seed = asked !== null && /^\d+$/.test(asked) && Number(asked) <= 2147483647
    ? Number(asked) : crypto.getRandomValues(new Uint32Array(1))[0] >>> 1;
let state = seed;
function random(n) {
    state = (Math.imul(state, 1664525) + 1013904223) >>> 0;
    return Math.floor(state / 4294967296 * n);
}
function shuffle(values) {
    for (let i = values.length - 1; i > 0; i--) {
        const j = random(i + 1);
        [values[i], values[j]] = [values[j], values[i]];
    }
    return values;
}
const variant = seed % 3;
const screens = [
    ['Добрый день', 'Магазин и личные сервисы',
        ['Мой кабинет','Мои покупки','Доставка'][variant],
        [['Пункты выдачи','Бонусная карта'],['Мои карты','Получение и возврат'],['Личный кабинет','Адресная книга']][variant]],
    ['Личный раздел', 'Информация о покупках и услугах',
        ['История покупок','Активные заказы','Мои отправления'][variant],
        ['Чеки об оплате','Условия получения']],
    ['Ваши заказы', 'Выберите отправление',
        ['Оплачен · ждёт в пункте','Самовывоз · готов к выдаче','В пункте · оплачен'][variant],
        ['Самовывоз · ждёт оплаты','Оплачен · у курьера']],
    ['Заказ № 2481', 'Оплачен и готов к выдаче до пятницы',
        ['Детали получения','Электронный пропуск','Забрать в пункте'][variant],
        ['Маршрут до пункта','Кассовый чек']],
    ['Самовывоз', 'Для выдачи предъявите сотруднику данные заказа',
        ['Показать штрихкод','Открыть код выдачи','Показать код'][variant],
        ['Номер заказа','Код бонусной карты']]
].map(([title, note, correct, other]) => ({
    title, note, choices: shuffle([correct,...other]).map((label, i) => ({
        label: 'ABC'[i] + ' ' + label, kind: label === correct ? 'advance' : 'detour'
    }))
}));
const code = String(100000 + random(900000));
const attempts = [];
const run_id = crypto.randomUUID();
field.dataset.run = run_id;
const started = performance.now();
let progress = 0;
let branch = '';
let current;
function render() {
    const ok = progress === screens.length;
    current = ok ? {title:'Код получения',note:'Заказ № 2481 · покажите сотруднику пункта выдачи',choices:[]}
        : branch ? {title:branch.slice(2),note:'Здесь нет информации о выдаче оплаченного заказа.',choices:[{label:'R Назад',kind:'back'}]}
        : screens[progress];
    const h = document.createElement('h1');
    const p = document.createElement('p');
    h.textContent = current.title;
    p.textContent = current.note;
    const nav = document.createElement('nav');
    for (const choice of current.choices) {
        const button = document.createElement('button');
        const badge = document.createElement('span');
        badge.textContent = choice.label[0];
        button.append(badge, document.createTextNode(' ' + choice.label.slice(2)));
        button.insertAdjacentHTML('beforeend','<svg viewBox="0 0 24 24" fill="none" stroke-width="2" aria-hidden="true"><path d="m9 5 7 7-7 7"/></svg>');
        nav.append(button);
    }
    if (ok) {
        const value = document.createElement('strong');
        value.textContent = code;
        nav.append(value);
    }
    field.replaceChildren(h,p,nav);
    const previous = attempts.findLast(a => a.kind !== 'miss');
    if (previous) {
        const path = document.createElement('small');
        path.className = 'path';
        path.textContent = 'Выбрано · ' + previous.label;
        field.prepend(path);
    }
    const count = kind => attempts.filter(a => a.kind === kind).length;
    field.dataset.result = JSON.stringify({seed,run_id,ok,required:screens.length,progress,attempts,
        misses:count('miss'),wrong_turns:count('detour'),returns:count('back'),extra_clicks:attempts.length-progress,
        first_pass:ok && attempts.length===progress,recovered:ok && attempts.length>progress});
}
let down;
let up;
function hit(e) {
    return [...field.querySelectorAll('button')].indexOf(e.target.closest('button'));
}
document.addEventListener('pointerdown', e => {
    if (!e.isTrusted) return;
    down = e.button === 0 && e.pointerType === 'mouse' ? hit(e) : null;
    up = null;
});
document.addEventListener('pointerup', e => {
    if (e.isTrusted && e.button === 0 && e.pointerType === 'mouse') up = hit(e);
});
document.addEventListener('click', e => {
    if (!e.isTrusted || e.detail < 1 || e.button !== 0 || down === null || up === null || progress === screens.length) return;
    const index = hit(e);
    const chosen = down === index && up === index ? current.choices[index] : null;
    down = up = null;
    const {label,kind} = chosen || {label:'',kind:'miss'};
    if (kind === 'advance') progress++;
    if (kind === 'detour') branch = label;
    if (kind === 'back') branch = '';
    attempts.push({label,kind,progress,ms:Math.round(performance.now()-started)});
    render();
});
render();
