import asyncio
import os
from collections import deque
from collections import Counter
from contextlib import asynccontextmanager
from itertools import count
from pathlib import Path
from time import perf_counter, time
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from playwright.async_api import Error as BrowserError, async_playwright
from pydantic import BaseModel, ConfigDict, Field
from cases import TARGET_ACTIONS, CaseStore, case_urls, new_messages, page_state, sensitive_url, state_key, target_key, target_state
from preview import PagePreview


ROOT = Path(__file__).resolve().parent
DOM_SCRIPT = (ROOT / 'dom.js').read_text(encoding='utf-8')
ARTICLE_SCRIPT = (ROOT / 'article.js').read_text(encoding='utf-8')
POINTER_SCRIPT = (ROOT / 'pointer.js').read_text(encoding='utf-8')
PORT = int(os.getenv('AGENT_BROWSER_PORT', '8091'))
BASE_URL = f'http://127.0.0.1:{PORT}'
SNAPSHOT_IDS = count(int(time() * 1000) * 1000)
BROWSER_OPTIONS = dict(viewport={'width': 1100, 'height': 820}, accept_downloads=False, service_workers='block')


def origin(url):
    try:
        parts = urlsplit(url)
        if parts.scheme in {'http', 'https'} and parts.hostname and not (parts.username or parts.password):
            return (parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == 'https' else 80))
    except ValueError:
        return None
    return None


class Point(BaseModel):
    model_config = ConfigDict(extra='forbid')
    x: float = Field(ge=0, allow_inf_nan=False)
    y: float = Field(ge=0, allow_inf_nan=False)


class Action(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: Literal['navigate', 'click', 'fill', 'select', 'press', 'scroll', 'reveal']
    snapshot_id: int | None = Field(default=None, ge=1)
    element: str | None = Field(default=None, pattern=r'^e[1-9][0-9]{0,2}$')
    url: str | None = Field(default=None, max_length=2048)
    value: str | None = Field(default=None, max_length=8000)
    key: Literal['Enter', 'Escape', 'Tab', 'Shift+Tab', 'ArrowDown', 'ArrowUp', 'ArrowLeft', 'ArrowRight', 'Space'] | None = None
    pixels: int = Field(default=500, ge=-1500, le=1500)
    point: Point | None = None


class ActionError(Exception):
    def __init__(self, code, message):
        self.code = code
        self.message = message


class Name(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=100)


class Control(BaseModel):
    model_config = ConfigDict(extra='forbid')
    owner: Literal['agent', 'human']
    embedded: bool = False


class Viewport(BaseModel):
    model_config = ConfigDict(extra='forbid')
    width: int = Field(ge=320, le=1920)
    height: int = Field(ge=240, le=1200)


class PreviewInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: Literal['click', 'scroll', 'text', 'press']
    frame_id: int = Field(ge=1)
    x: float = Field(default=0, ge=0, lt=1, allow_inf_nan=False)
    y: float = Field(default=0, ge=0, lt=1, allow_inf_nan=False)
    pixels: int = Field(default=0, ge=-1200, le=1200)
    value: str = Field(default='', max_length=4000)
    key: str = Field(default='', max_length=24)


TARGET_ERRORS = {
    'stale_snapshot': 'Снимок устарел. Повторите выбор по новому снимку.',
    'target_changed': 'Элемент изменился или исчез. Выберите цель из нового снимка.',
    'target_blocked': 'Элемент сейчас недоступен. Проверьте активный диалог и состояние страницы.',
    'blocked': 'Элемент перекрыт или обрезан списком. Проверьте активный диалог или попробуйте reveal.',
    'offscreen': 'Элемент за пределами экрана. Используйте reveal для его ID.',
}

ARTICLE_ERRORS = {
    'stale_snapshot': 'Снимок устарел. Обновите DOM перед чтением.',
    'article_ambiguous': 'На странице несколько областей статьи. Откройте одну из них.',
    'article_unavailable': 'Откройте статью в поддерживаемой области страницы.',
}


TRACE_ERRORS = {*TARGET_ERRORS, *ARTICLE_ERRORS, 'origin_not_allowed', 'navigation_failed',
                'unknown_element', 'missing_value', 'missing_key', 'action_failed', 'human_control'}

HUMAN_CONTROL = {'ok': False, 'error': {'code': 'human_control', 'message': 'Браузер под ручным управлением. Верните управление агенту.'}}
BROWSER_CLOSED = {'ok': False, 'error': {'code': 'browser_closed', 'message': 'Окно Chromium закрыто. Перезапустите прототип с параметром -Visible.'}}


class Activity:
    def __init__(self):
        self.events = deque(maxlen=120)
        self.revision = 0

    @asynccontextmanager
    async def record(self, operation, element=None, snapshot_id=None):
        self.revision += 1
        event = {'id': self.revision, 'at': round(time() * 1000), 'operation': operation, 'status': 'running'}
        if element is not None:
            event['element'] = element
        if snapshot_id is not None:
            event['snapshot_id'] = snapshot_id
        self.events.append(event)
        started = perf_counter()
        outcome = {'status': 'error', 'error': 'action_failed'}
        try:
            yield outcome
        except asyncio.CancelledError:
            outcome.update(status='cancelled', error=None)
            raise
        finally:
            event.update(status=outcome['status'], duration_ms=round((perf_counter() - started) * 1000, 1))
            if outcome.get('error'):
                event['error'] = outcome['error']
            self.revision += 1


def trace_result(event, result):
    if result.get('ok'):
        event.update(status='ok', error='snapshot_unavailable' if result.get('snapshot_error') else None)
        return
    code = result.get('error', {}).get('code')
    event.update(status='error', error=code if code in TRACE_ERRORS else 'action_failed')


class AgentBrowser:
    def __init__(self, page, allowed_origins, headed=False):
        self.page = page
        self.allowed_origins = allowed_origins
        self.headed = headed
        self.control_owner = 'agent'
        self.lock = asyncio.Lock()
        self.targets = None
        self.snapshot_id = 0
        self.snapshot_url = ''
        self.element_count = 0
        self.viewport_revision = 1
        self.preview = None
        self.snapshot = None
        self.recording = None
        self.name = 'Основная'
        self.session_id = 'main'
        self.activity = Activity()

    async def set_control(self, owner, embedded=False):
        if owner == 'human' and not embedded:
            await self.page.bring_to_front()
        if self.control_owner != owner:
            await self.invalidate_snapshot()
            self.control_owner = owner
            if owner == 'human' and self.recording is not None:
                self.recording['error'] = 'После ручного управления начните новую запись.'
            if self.preview is not None:
                self.preview.invalidate()

    async def invalidate_snapshot(self):
        await self.close()
        self.element_count = 0
        self.snapshot_id = next(SNAPSHOT_IDS)

    async def resize(self, viewport):
        if self.control_owner != 'human':
            raise ActionError('agent_control', 'Сначала возьмите управление.')
        size = viewport.model_dump()
        if self.page.viewport_size != size:
            await self.invalidate_snapshot()
            if self.preview is not None:
                self.preview.invalidate()
            await self.page.set_viewport_size(size)
            self.viewport_revision += 1
            if self.preview is not None:
                self.preview.invalidate()
        return {**size, 'revision': self.viewport_revision}

    async def manual_input(self, request):
        if self.control_owner != 'human':
            raise ActionError('agent_control', 'Сначала возьмите управление.')
        frame = self.preview.latest if self.preview else None
        size = self.page.viewport_size
        if not frame or frame['id'] != request.frame_id or frame['url'] != self.page.url or not size or any(
            size[key] != frame[key] for key in ('width', 'height')
        ):
            raise ActionError('stale_frame', 'Кадр изменился. Дождитесь обновления и повторите действие.')
        if request.action == 'press' and request.key not in {
            'Enter', 'Tab', 'Shift+Tab', 'Escape', 'Backspace', 'Delete', 'ArrowUp', 'ArrowDown',
            'ArrowLeft', 'ArrowRight', 'Home', 'End', 'PageUp', 'PageDown', 'Control+a',
        }:
            raise ActionError('unsupported_key', 'Клавиша недоступна в превью.')
        point = {key: getattr(request, key) * size[dimension] for key, dimension in (('x', 'width'), ('y', 'height'))}
        self.preview.invalidate()
        if request.action == 'click':
            await self.page.mouse.click(point['x'], point['y'])
            self.preview.mark(point)
        elif request.action == 'scroll':
            await self.page.mouse.move(point['x'], point['y'])
            await self.page.mouse.wheel(0, request.pixels)
        elif request.action == 'text':
            await self.page.keyboard.insert_text(request.value)
        elif request.action == 'press':
            await self.page.keyboard.press(request.key)

    async def close(self):
        if self.targets is not None:
            await self.targets.dispose()
            self.targets = None

    async def observe(self, query='', offset=0, limit=40, target=None):
        started = perf_counter()
        if self.page.url == 'about:blank':
            await self.navigate(BASE_URL + '/demo')
        await self.close()
        bundle = await self.page.evaluate_handle(DOM_SCRIPT, {'query': query, 'offset': offset, 'limit': limit, 'target': target})
        try:
            state = await bundle.evaluate('result => result.snapshot')
            self.targets = await bundle.get_property('targets')
        finally:
            await bundle.dispose()
        self.snapshot_id = next(SNAPSHOT_IDS)
        self.snapshot_url = state['url']
        self.element_count = len(state['elements'])
        state['viewport']['revision'] = self.viewport_revision
        self.snapshot = dict(state, snapshot_id=self.snapshot_id, session_id=self.session_id,
                             collect_ms=round((perf_counter() - started) * 1000, 1))
        return self.snapshot

    async def target_observation(self, key, limit=2):
        return await self.page.evaluate(f'params => ({DOM_SCRIPT})(params).snapshot',
                                        {'query': '', 'offset': 0, 'limit': limit, 'target': key})

    async def case_target_state(self, target):
        probe = await self.target_observation(state_key(target))
        return target_state(probe['elements'][0]) if probe['total'] == 1 else None

    async def recording_step(self, action):
        before = self.snapshot
        if before is None:
            return None
        step = action.model_dump(exclude={'snapshot_id', 'element', 'point'}, exclude_none=True)
        for key in ('pixels', 'key', 'value', 'url'):
            if key not in {'scroll': {'pixels'}, 'press': {'key'}, 'fill': {'value'},
                           'select': {'value'}, 'navigate': {'url'}}.get(action.action, set()):
                step.pop(key, None)
        if any(sensitive_url(url) for url in (before['url'], action.url) if url):
            return None
        step['before'] = page_state(before)
        if action.action in TARGET_ACTIONS:
            item = next((e for e in before['elements'] if e['id'] == action.element), None)
            if not item or item.get('masked') or action.point:
                return None
            key = target_key(item)
            if not any(key.get(field) for field in ('name', 'test_id', 'node')):
                return None
            if (await self.target_observation(key, limit=0))['total'] != 1:
                return None
            step['target'] = key
            state = target_state(item)
            if action.action == 'click' and state:
                step['before']['target_state'] = state
        if action.action == 'press' and action.key != 'Escape':
            return None
        return step

    async def recording_effect(self, step, result):
        before = step['before']
        snapshot = result['snapshot']
        for attempt in range(4):
            if sensitive_url(snapshot['url']):
                return None
            after = page_state(snapshot)
            after['messages'] = new_messages(before, after)
            if 'target_state' in before and before['url'] == after['url']:
                state = await self.case_target_state(step['target'])
                if state is not None:
                    after['target_state'] = state
            if (step['action'] not in {'click', 'press'} or after['url'] != before['url'] or
                after['dialog'] != before['dialog'] or after['messages'] or
                ('target_state' in after and after['target_state'] != before.get('target_state')) or attempt == 3):
                result['snapshot'] = snapshot
                return after
            await asyncio.sleep(.15)
            snapshot = await self.observe()

    async def act_and_record(self, action):
        recording = self.recording
        if recording is None or recording.get('error'):
            return await self.act(action)
        started = perf_counter()
        step = None
        try:
            step = await self.recording_step(action)
        except BrowserError:
            pass
        result = await self.act(action)
        if not result['ok']:
            recording['error'] = 'Шаг завершился ошибкой. Начните запись заново.'
        elif step is None or 'snapshot' not in result or len(recording['steps']) >= 200:
            recording['error'] = 'Шаг нельзя надёжно записать. Начните новую запись.'
        else:
            try:
                after = await self.recording_effect(step, result)
            except BrowserError:
                after = None
            if after is None:
                recording['error'] = 'Контрольное состояние недоступно для записи. Начните новую запись.'
            else:
                step['after'] = after
                recording['steps'].append(step)
        result['elapsed_ms'] = round((perf_counter() - started) * 1000, 1)
        return result

    async def read_article(self, snapshot_id, offset, limit):
        error = 'stale_snapshot'
        if self.targets is not None and snapshot_id == self.snapshot_id:
            try:
                result = await self.page.evaluate(ARTICLE_SCRIPT, {
                    'targets': self.targets, 'url': self.snapshot_url, 'offset': offset, 'limit': limit,
                })
                error = result.pop('error', None)
                if error is None:
                    return dict(result, ok=True, url=self.snapshot_url, snapshot_id=snapshot_id)
            except BrowserError:
                error = 'stale_snapshot'
        return {'ok': False, 'error': {'code': error, 'message': ARTICLE_ERRORS[error]}}

    async def navigate(self, url):
        if not url or origin(url) not in self.allowed_origins:
            raise ActionError('origin_not_allowed', 'Укажите URL из разрешённых для этой сессии сайтов.')
        if origin(url) == origin(BASE_URL) and urlsplit(url).path != '/demo':
            raise ActionError('origin_not_allowed', 'На адресе прототипа можно открывать только /demo.')
        try:
            await self.page.goto(url, wait_until='domcontentloaded', timeout=10000)
        except BrowserError as exc:
            raise ActionError('navigation_failed', 'Переход не завершился. Проверьте адрес и доступность страницы.') from exc

    async def use_target(self, action):
        index = int(action.element[1:]) - 1 if action.element else -1
        if not 0 <= index < self.element_count:
            raise ActionError('unknown_element', 'Укажите ID элемента из текущего снимка.')
        target = await self.targets.evaluate_handle('(targets, index) => targets[index].el', index)
        try:
            point = action.point.model_dump() if action.point is not None else None
            reason = await self.targets.evaluate('(targets, [index, point]) => targets[index].validate(point)', [index, point])
            if reason and not (action.action == 'reveal' and reason in {'blocked', 'offscreen'}):
                raise ActionError(reason, TARGET_ERRORS[reason])
            if action.action == 'reveal':
                await target.evaluate('element => element.scrollIntoView({block:"center",inline:"nearest",behavior:"instant"})')
                await self.page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => resolve()))')
            elif action.action == 'click':
                await self.click_target_point(target, index, point)
            elif action.action == 'fill':
                await target.as_element().fill(action.value, timeout=1500)
            elif action.action == 'select':
                await target.as_element().select_option(value=action.value, timeout=1500)
        finally:
            await target.dispose()

    async def click_target_point(self, target, index, point):
        point = point or await self.targets.evaluate('(targets, index) => targets[index].point()', index)
        if not point:
            raise ActionError('offscreen', TARGET_ERRORS['offscreen'])
        await self.page.mouse.move(point['x'], point['y'])
        check = await self.targets.evaluate('''(targets, [index, point]) => {
            const entry = targets[index], error = entry.validate(point);
            if (error) return {error};
            const rect = entry.el.getBoundingClientRect(), style = getComputedStyle(entry.el);
            return {position:{x:point.x-rect.left-parseFloat(style.borderLeftWidth),
                y:point.y-rect.top-parseFloat(style.borderTopWidth)}};
        }''', [index, point])
        if check.get('error'):
            code = check['error']
            raise ActionError(code, TARGET_ERRORS[code])
        await target.as_element().click(position=check['position'], timeout=1500)
        if self.preview is not None:
            self.preview.mark(point)

    async def act(self, action):
        started = perf_counter()
        result = {'ok': False}
        try:
            if action.action == 'navigate':
                await self.navigate(action.url)
            else:
                if self.targets is None or action.snapshot_id != self.snapshot_id:
                    raise ActionError('stale_snapshot', 'Снимок устарел. Повторите выбор по новому снимку.')
                if not await self.targets.evaluate('targets => targets.isCurrent()'):
                    raise ActionError('stale_snapshot', TARGET_ERRORS['stale_snapshot'])
                if action.action in {'click', 'fill', 'select', 'reveal'}:
                    if action.action in {'fill', 'select'} and action.value is None:
                        raise ActionError('missing_value', 'Для этого действия нужно значение value.')
                    await self.use_target(action)
                elif action.action == 'press':
                    if not action.key:
                        raise ActionError('missing_key', 'Укажите клавишу key.')
                    await self.page.keyboard.press(action.key)
                elif action.action == 'scroll':
                    await self.page.evaluate('pixels => window.scrollBy({top:pixels,behavior:"instant"})', action.pixels)
            result['ok'] = True
        except ActionError as exc:
            result['error'] = {'code': exc.code, 'message': exc.message}
        except BrowserError:
            result['error'] = {'code': 'action_failed', 'message': 'Браузер не подтвердил действие. Сверьте результат и новый снимок перед повтором.'}
        try:
            result['snapshot'] = await self.observe()
        except BrowserError:
            result['snapshot_error'] = 'Страница обновляется. Запросите observe отдельно.'
        result['elapsed_ms'] = round((perf_counter() - started) * 1000, 1)
        return result


async def prepare_context(context, allowed, headed):
    async def route_request(route):
        url = route.request.url
        permitted = origin(url) in allowed
        if origin(url) == origin(BASE_URL):
            permitted = urlsplit(url).path == '/demo'
        await (route.continue_() if permitted else route.abort())

    await context.route('**/*', route_request)
    if headed:
        await context.add_init_script(POINTER_SCRIPT)


def attach_browser(page, allowed, headed):
    browser = AgentBrowser(page, allowed, headed=headed)
    browser.preview = PagePreview(page)

    def navigation(frame):
        if frame == page.main_frame:
            browser.preview.invalidate()

    page.on('popup', lambda popup: asyncio.create_task(popup.close()))
    page.on('framenavigated', navigation)
    return browser


async def close_browser(browser):
    await browser.preview.close()
    await browser.close()


@asynccontextmanager
async def lifespan(app):
    allowed = {origin(BASE_URL)}
    allowed.update(filter(None, (origin(value.strip()) for value in os.getenv('AGENT_BROWSER_ORIGINS', '').split(','))))
    headed = os.getenv('AGENT_BROWSER_HEADED') == '1'
    async with async_playwright() as playwright:
        runtime = Path(os.getenv('AGENT_BROWSER_RUNTIME', str(ROOT / '.tmp')))
        runtime.mkdir(parents=True, exist_ok=True)
        context = await playwright.chromium.launch_persistent_context(
            str(runtime / 'browser-profile'), headless=not headed, **BROWSER_OPTIONS,
            executable_path=playwright.chromium.executable_path, args=['--disable-crash-reporter'],
        )
        await prepare_context(context, allowed, headed)
        if os.getenv('AGENT_BROWSER_KEEP_COOKIES') != '1':
            await context.clear_cookies()
        page = await context.new_page()
        for previous in list(context.pages):
            if previous != page:
                await previous.close()
        browser = attach_browser(page, allowed, headed)
        app.state.browser = browser
        app.state.sessions = {'main': browser}
        app.state.chromium = playwright.chromium
        app.state.extra_browser = None
        app.state.sessions_lock = asyncio.Lock()
        app.state.case_store = CaseStore(runtime / 'cases.json')
        try:
            yield
        finally:
            for current in app.state.sessions.values():
                await close_browser(current)
            if app.state.extra_browser is not None:
                await app.state.extra_browser.close()
            await context.close()


app = FastAPI(title='Tabrin', lifespan=lifespan)
activity = Activity()


@app.middleware('http')
async def local_client(request: Request, call_next):
    expected_host = f'127.0.0.1:{PORT}'
    if request.headers.get('host') != expected_host:
        return JSONResponse({'detail': f'Откройте {BASE_URL}.'}, status_code=403)
    if request.url.path.startswith('/api/') and (
        request.headers.get('sec-fetch-site') in {'cross-site', 'same-site'}
        or request.headers.get('origin') not in {None, BASE_URL}
    ):
        return JSONResponse({'detail': 'API доступен из локальной консоли или CLI.'}, status_code=403)
    response = await call_next(request)
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.get('/')
async def workspace():
    return FileResponse(ROOT / 'trace.html')


@app.get('/console')
async def console():
    return FileResponse(ROOT / 'console.html')


@app.get('/demo')
async def demo():
    return FileResponse(ROOT / 'demo.html')


@app.get('/trace')
async def trace_page():
    return FileResponse(ROOT / 'trace.html')


def browser_scope(request):
    session = request.query_params.get('session', 'main')
    if session == 'main':
        browser = app.state.browser
        return browser, getattr(browser, 'activity', activity)
    browser = getattr(app.state, 'sessions', {}).get(session)
    if browser is None:
        raise HTTPException(404, 'Сессия не найдена.')
    return browser, browser.activity


@app.get('/api/sessions')
async def list_sessions():
    return [{'id': b.session_id, 'name': b.name} for b in app.state.sessions.values()]


@app.post('/api/sessions', status_code=201)
async def create_session(body: Name):
    async with app.state.sessions_lock:
        if len(app.state.sessions) >= 8:
            raise HTTPException(409, 'Достигнут предел браузерных сессий.')
        if app.state.extra_browser is None:
            chromium = app.state.chromium
            app.state.extra_browser = await chromium.launch(
                headless=not app.state.browser.headed, executable_path=chromium.executable_path,
                args=['--disable-crash-reporter'],
            )
        main = app.state.browser
        context = await app.state.extra_browser.new_context(**BROWSER_OPTIONS)
        try:
            await prepare_context(context, main.allowed_origins, main.headed)
            browser = attach_browser(await context.new_page(), main.allowed_origins, main.headed)
        except BaseException:
            await context.close()
            raise
        browser.session_id = uuid4().hex[:12]
        browser.name = body.name
        app.state.sessions[browser.session_id] = browser
        return {'id': browser.session_id, 'name': browser.name}


@app.delete('/api/sessions/{session}')
async def delete_session(session: str):
    if session == 'main':
        raise HTTPException(409, 'Основная сессия доступна до остановки сервера.')
    async with app.state.sessions_lock:
        browser = app.state.sessions.pop(session, None)
        if browser is None:
            raise HTTPException(404, 'Сессия не найдена.')
        async with browser.lock:
            await close_browser(browser)
            await browser.page.context.close()
        if len(app.state.sessions) == 1 and app.state.extra_browser is not None:
            await app.state.extra_browser.close()
            app.state.extra_browser = None
    return {'ok': True}


def recording_status(browser):
    recording = browser.recording
    return None if recording is None else {'steps': len(recording['steps']), 'error': recording.get('error')}


@app.get('/api/cases')
async def list_cases(request: Request):
    browser, _ = browser_scope(request)
    return {'recording': recording_status(browser), 'cases': app.state.case_store.for_session(browser.session_id)}


@app.get('/api/cases/record')
async def get_recording(request: Request):
    browser, _ = browser_scope(request)
    return {'recording': recording_status(browser)}


@app.post('/api/cases/record')
async def begin_recording(request: Request):
    browser, _ = browser_scope(request)
    async with browser.lock:
        if browser.control_owner == 'human' or browser.recording is not None:
            raise HTTPException(409, 'Верните управление агенту или завершите текущую запись.')
        state = await browser.observe()
        if sensitive_url(state['url']):
            raise HTTPException(409, 'Запись недоступна на странице с конфиденциальным URL.')
        browser.recording = {'start_url': state['url'], 'steps': []}
        return {'recording': recording_status(browser), 'snapshot': state}


@app.post('/api/cases/cancel')
async def cancel_recording(request: Request):
    browser, _ = browser_scope(request)
    async with browser.lock:
        browser.recording = None
    return {'ok': True}


@app.post('/api/cases/save', status_code=201)
async def save_case(request: Request, body: Name):
    browser, _ = browser_scope(request)
    async with browser.lock:
        recording = browser.recording
        if not recording or not recording['steps'] or recording.get('error'):
            raise HTTPException(409, recording.get('error') if recording and recording.get('error')
                                else 'Запишите хотя бы одно действие.')
        case = app.state.case_store.add(body.name, recording)
        browser.recording = None
        return case


def matches_location(snapshot, expected):
    return snapshot is not None and snapshot['url'] == expected['url'] and snapshot['dialog'] == expected['dialog']


async def state_with_target(browser, snapshot, step, expected):
    state = page_state(snapshot)
    if 'target_state' in expected and not sensitive_url(snapshot['url']) and snapshot['url'] == expected['url']:
        state['target_state'] = await browser.case_target_state(step['target'])
    return state


async def replay_step(browser, step):
    key = step.get('target')
    action_fields = ('action', 'value', 'key', 'pixels', 'url')
    data = {field: step[field] for field in action_fields if field in step}
    snapshot = await browser.observe(target=key, limit=2 if key else 40)
    expected_before, expected_after = step['before'], step['after']
    before = await state_with_target(browser, snapshot, step, expected_before)
    if not matches_location(snapshot, expected_before) or (
        'target_state' in expected_before and before.get('target_state') != expected_before['target_state']
    ):
        return {'ok': False, 'reason': 'Исходная страница, диалог или состояние элемента отличаются.',
                'before': before, 'after': before}
    if key and snapshot['total'] != 1:
        return {'ok': False, 'reason': 'Цель отсутствует или неоднозначна.', 'before': before, 'after': before}
    action = Action(**data, snapshot_id=snapshot['snapshot_id'], element=snapshot['elements'][0]['id'] if key else None)
    async with browser.activity.record(action.action, action.element, action.snapshot_id) as event:
        result = await browser.act(action)
        after_snapshot = result.get('snapshot')
        after = None
        for attempt in range(11 if result['ok'] else 1):
            after = await state_with_target(browser, after_snapshot, step, expected_after) if after_snapshot else None
            if result['ok'] and matches_location(after_snapshot, expected_after) and (
                'target_state' not in expected_after or after.get('target_state') == expected_after['target_state']
            ) and Counter(new_messages(before, after)) >= Counter(expected_after['messages']):
                trace_result(event, {'ok': True})
                verified = bool(expected_after['messages'] or
                                expected_after['url'] != expected_before['url'] or
                                expected_after['dialog'] != expected_before['dialog'] or
                                ('target_state' in expected_after and
                                 expected_after['target_state'] != expected_before.get('target_state')))
                return {'ok': True, 'verified': verified}
            if result['ok'] and after_snapshot and sensitive_url(after_snapshot['url']):
                break
            if result['ok'] and attempt < 10:
                await asyncio.sleep(.2)
                after_snapshot = await browser.observe()
        if result['ok']:
            event.update(status='error', error='expectation_failed')
        else:
            trace_result(event, result)
        return {'ok': False, 'reason': result.get('error', {}).get('message', 'Результат отличается от сохранённого.'),
                'before': before, 'after': after}


@app.post('/api/cases/{case_id}/run')
async def run_case(case_id: str, request: Request):
    browser, activity = browser_scope(request)
    store = app.state.case_store
    case = store.cases.get(case_id)
    if case is None:
        raise HTTPException(404, 'Тест-кейс не найден.')
    if any(sensitive_url(url) for url in case_urls(case)):
        raise HTTPException(409, 'Запишите кейс заново со страницы без конфиденциального URL.')
    async with browser.lock:
        if browser.control_owner == 'human' or browser.recording is not None:
            raise HTTPException(409, 'Для прогона завершите запись и верните управление агенту.')
        results = []
        run_id = uuid4().hex[:12]
        async with activity.record('replay') as event:
            try:
                await browser.navigate(case['start_url'])
                for index, step in enumerate(case['steps'], 1):
                    result = await replay_step(browser, step)
                    results.append({'index': index, **result})
                    if not result['ok']:
                        break
            except (ActionError, BrowserError) as error:
                results.append({'index': len(results) + 1, 'ok': False,
                                'reason': getattr(error, 'message', 'Страница стала недоступна.')})
            ok = len(results) == len(case['steps']) and all(step['ok'] for step in results)
            run = {'id': run_id, 'at': int(time()), 'ok': ok, 'steps': results,
                   'session_id': browser.session_id, 'session_name': browser.name}
            if not ok and not browser.page.is_closed() and not sensitive_url(browser.page.url):
                folder = store.path.parent / 'case-artifacts'
                folder.mkdir(exist_ok=True)
                try:
                    await browser.page.screenshot(path=str(folder / f'{run_id}.jpg'), type='jpeg', quality=78, timeout=3000)
                except BrowserError:
                    pass
                else:
                    run['screenshot'] = f'/api/case-artifacts/{run_id}'
            store.remember(case_id, browser.session_id, run)
            event.update(status='ok' if ok else 'error', **({} if ok else {'error': 'case_failed'}))
        return run


@app.get('/api/case-artifacts/{run_id}')
async def case_artifact(run_id: str):
    if len(run_id) != 12 or any(letter not in '0123456789abcdef' for letter in run_id):
        raise HTTPException(404, 'Снимок не найден.')
    path = app.state.case_store.path.parent / 'case-artifacts' / f'{run_id}.jpg'
    if not path.is_file():
        raise HTTPException(404, 'Снимок не найден.')
    return FileResponse(path, media_type='image/jpeg')


@app.get('/api/trace')
async def trace(request: Request, revision: int | None = Query(None, ge=0)):
    browser, activity = browser_scope(request)
    if revision == activity.revision:
        return Response(status_code=204)
    return {'revision': activity.revision, 'events': list(activity.events),
            'control': {'owner': browser.control_owner, 'headed': browser.headed},
            'page_url': browser.page.url if browser.page.url != 'about:blank' else ''}


@app.post('/api/control')
async def control(request: Request, change: Control):
    browser, activity = browser_scope(request)
    async with browser.lock:
        if change.owner == 'human' and not browser.headed and not change.embedded:
            return JSONResponse({'detail': 'Запустите локальный браузер с параметром -Visible.'}, status_code=409)
        if browser.page.is_closed():
            return JSONResponse(BROWSER_CLOSED, status_code=409)
        if change.owner == 'human' and browser.page.url == 'about:blank':
            await browser.navigate(BASE_URL + '/demo')
        if change.embedded:
            await browser.set_control(change.owner, embedded=True)
        else:
            await browser.set_control(change.owner)
        activity.revision += 1
        return {'owner': browser.control_owner, 'headed': browser.headed}


@app.get('/api/preview')
async def preview(request: Request, after: int = Query(0, ge=0)):
    browser, activity = browser_scope(request)
    if browser.page.is_closed():
        return JSONResponse(BROWSER_CLOSED, status_code=409)
    try:
        if browser.page.url == 'about:blank':
            async with browser.lock:
                if browser.page.url == 'about:blank':
                    await browser.navigate(BASE_URL + '/demo')
        data = await browser.preview.read(after)
        data['viewport'] = {**(browser.page.viewport_size or {}), 'revision': browser.viewport_revision}
        return data
    except BrowserError:
        return JSONResponse({'detail': 'Превью недоступно.'}, status_code=503)


@app.post('/api/preview/input')
async def preview_input(request: Request, command: PreviewInput):
    browser, activity = browser_scope(request)
    async with browser.lock:
        try:
            await browser.manual_input(command)
            activity.revision += 1
            return {'ok': True}
        except ActionError as exc:
            return JSONResponse({'error': {'code': exc.code, 'message': exc.message}}, status_code=409)
        except BrowserError:
            return JSONResponse(BROWSER_CLOSED, status_code=409)


@app.post('/api/preview/viewport')
async def preview_viewport(request: Request, viewport: Viewport):
    browser, activity = browser_scope(request)
    async with browser.lock:
        try:
            return await browser.resize(viewport)
        except ActionError as exc:
            return JSONResponse({'error': {'code': exc.code, 'message': exc.message}}, status_code=409)
        except BrowserError:
            return JSONResponse(BROWSER_CLOSED, status_code=409)


@app.get('/api/observe')
async def observe(request: Request, query: str = Query('', max_length=160), offset: int = Query(0, ge=0), limit: int = Query(40, ge=1, le=100)):
    browser, activity = browser_scope(request)
    async with browser.lock:
        if browser.page.is_closed():
            return JSONResponse(BROWSER_CLOSED, status_code=409)
        if browser.control_owner == 'human':
            return JSONResponse(HUMAN_CONTROL, status_code=409)
        async with activity.record('observe') as event:
            result = await browser.observe(query, offset, limit)
            trace_result(event, {'ok': True})
            return result


@app.post('/api/act')
async def act(request: Request, action: Action):
    browser, activity = browser_scope(request)
    async with browser.lock:
        if browser.page.is_closed():
            return BROWSER_CLOSED
        if browser.control_owner == 'human':
            return HUMAN_CONTROL
        async with activity.record(action.action, action.element, action.snapshot_id) as event:
            if isinstance(browser, AgentBrowser):
                result = await browser.act_and_record(action)
            else:
                result = await browser.act(action)
            trace_result(event, result)
            return result


@app.get('/api/screenshot')
async def screenshot(request: Request):
    browser, activity = browser_scope(request)
    async with browser.lock:
        if browser.page.is_closed():
            return JSONResponse(BROWSER_CLOSED, status_code=409)
        if browser.control_owner == 'human':
            return JSONResponse(HUMAN_CONTROL, status_code=409)
        async with activity.record('screenshot') as event:
            if browser.page.url == 'about:blank':
                await browser.navigate(BASE_URL + '/demo')
            image = await browser.page.screenshot(type='jpeg', quality=78, timeout=6000)
            trace_result(event, {'ok': True})
        return Response(image, media_type='image/jpeg', headers={'Cache-Control': 'no-store'})


@app.get('/api/article')
async def article(request: Request, snapshot_id: int = Query(ge=1), offset: int = Query(0, ge=0), limit: int = Query(4000, ge=1, le=12000)):
    browser, activity = browser_scope(request)
    async with browser.lock:
        if browser.page.is_closed():
            return BROWSER_CLOSED
        if browser.control_owner == 'human':
            return HUMAN_CONTROL
        async with activity.record('article', snapshot_id=snapshot_id) as event:
            result = await browser.read_article(snapshot_id, offset, limit)
            trace_result(event, result)
            return result
