import asyncio
import os
import re
from collections import deque
from collections import Counter
from contextlib import asynccontextmanager
from hashlib import sha256
from itertools import count
from pathlib import Path
from time import perf_counter, time
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from playwright.async_api import Error as BrowserError, async_playwright
from playwright.async_api import TimeoutError as BrowserTimeout
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from case_reports import report_html, set_report_html
from case_transfer import TRANSFER_FORMAT, CaseBundle, CaseSet, case_contents, exported_case, import_bundle
from cases import TARGET_ACTIONS, CaseStore, case_urls, new_messages, page_state, sensitive_data, sensitive_step, sensitive_url, state_key, target_key, target_state
from files import FILE_ID, case_file_bindings, downloads_in, file_path, file_reference, register_upload, save_download
from preview import PagePreview


ROOT = Path(__file__).resolve().parent
DOM_SCRIPT = (ROOT / 'dom.js').read_text(encoding='utf-8')
DOCUMENT_STATUS_SCRIPT = "() => performance.getEntriesByType('navigation')[0]?.responseStatus"
ARTICLE_SCRIPT = (ROOT / 'article.js').read_text(encoding='utf-8')
POINTER_SCRIPT = (ROOT / 'pointer.js').read_text(encoding='utf-8')
PORT = int(os.getenv('AGENT_BROWSER_PORT', '8091'))
BASE_URL = f'http://127.0.0.1:{PORT}'
SNAPSHOT_IDS = count(int(time() * 1000) * 1000)
BROWSER_OPTIONS = dict(viewport={'width': 1100, 'height': 820}, accept_downloads=True, service_workers='block')


def origin(url):
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if parts.scheme in {'http', 'https'} and host and parts.username is None and parts.password is None:
            if not host.isascii():
                host = host.encode('idna').decode('ascii')
            port = parts.port
            if port != 0:
                return (parts.scheme, host, port if port is not None else (443 if parts.scheme == 'https' else 80))
    except ValueError:
        return None
    return None


TABRIN_ORIGIN = origin(BASE_URL)


def configured_origin(url):
    value = url.strip()
    if '://' not in value:
        value = 'https://' + value
    address = origin(value)
    if address is None or any(character.isspace() or character == '\\' for character in address[1]):
        raise HTTPException(422, 'Введите адрес сайта с http:// или https://.')
    if address == TABRIN_ORIGIN:
        raise HTTPException(422, 'Демостраница Tabrin уже доступна.')
    return address


def origin_url(address):
    scheme, host, port = address
    if ':' in host:
        host = f'[{host}]'
    suffix = '' if port == (443 if scheme == 'https' else 80) else f':{port}'
    return f'{scheme}://{host}{suffix}'


class SiteSettings:
    def __init__(self, origins):
        self.origins = set(origins) - {TABRIN_ORIGIN}
        self.restricted = True

    def allows(self, url):
        address = origin(url)
        if address == TABRIN_ORIGIN:
            return urlsplit(url).path == '/demo'
        return address is not None and (not self.restricted or address in self.origins)

    def snapshot(self):
        return {'restricted': self.restricted, 'origins': sorted(map(origin_url, self.origins)),
                'demo_url': BASE_URL + '/demo'}


class SiteSettingsChange(BaseModel):
    model_config = ConfigDict(extra='forbid')

    restricted: bool | None = None
    add: str | None = Field(default=None, min_length=1, max_length=2048)
    remove: str | None = Field(default=None, min_length=1, max_length=2048)


class NavigationAddress(BaseModel):
    model_config = ConfigDict(extra='forbid')

    url: str = Field(min_length=1, max_length=2048)


class Point(BaseModel):
    model_config = ConfigDict(extra='forbid')
    x: float = Field(ge=0, allow_inf_nan=False)
    y: float = Field(ge=0, allow_inf_nan=False)


class Action(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: Literal['navigate', 'back', 'click', 'fill', 'select', 'press', 'scroll', 'reveal', 'upload']
    snapshot_id: int | None = Field(default=None, ge=1)
    element: str | None = Field(default=None, pattern=r'^e[1-9][0-9]{0,2}$')
    url: str | None = Field(default=None, max_length=2048)
    value: str | None = Field(default=None, max_length=8000)
    file_id: str | None = Field(default=None, pattern=FILE_ID)
    key: Literal['Enter', 'Escape', 'Tab', 'Shift+Tab', 'ArrowDown', 'ArrowUp', 'ArrowLeft', 'ArrowRight', 'Space'] | None = None
    pixels: int = Field(default=500, ge=-1500, le=1500)
    point: Point | None = None
    shift: bool | None = None


class ActionError(Exception):
    def __init__(self, code, message, http_status=None):
        self.code = code
        self.message = message
        self.http_status = http_status

    def result(self):
        error = {'code': self.code, 'message': self.message}
        if self.http_status is not None:
            error['http_status'] = self.http_status
        return {'ok': False, 'error': error}


class Name(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=100)


class RecordingName(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)

    name: str | None = Field(default=None, min_length=1, max_length=100)


class RunOptions(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    stand: str | None = Field(default=None, max_length=160)
    role: str | None = Field(default=None, max_length=80)


class RunAssessment(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    actor: Literal['agent', 'human']
    verdict: Literal['ok', 'not_ok', 'blocked', 'review']
    reason: str = Field(min_length=1, max_length=2000)
    step: int = Field(ge=1)


class Control(BaseModel):
    model_config = ConfigDict(extra='forbid')
    owner: Literal['agent', 'human']
    embedded: bool = False


class Viewport(BaseModel):
    model_config = ConfigDict(extra='forbid')
    width: int = Field(ge=320, le=1920)
    height: int = Field(ge=240, le=1200)


class FramePoint(BaseModel):
    model_config = ConfigDict(extra='forbid')
    x: float = Field(ge=0, lt=1, allow_inf_nan=False)
    y: float = Field(ge=0, lt=1, allow_inf_nan=False)


class PreviewInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: Literal['click', 'drag', 'scroll', 'text', 'press']
    frame_id: int = Field(ge=1)
    x: float = Field(default=0, ge=0, lt=1, allow_inf_nan=False)
    y: float = Field(default=0, ge=0, lt=1, allow_inf_nan=False)
    pixels: int = Field(default=0, ge=-1200, le=1200)
    value: str = Field(default='', max_length=4000)
    key: str = Field(default='', max_length=24)
    end: FramePoint | None = None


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


ACCESS_ERRORS = {
    401: ('site_sign_in_required', 'Сайт требует входа (HTTP 401).'),
    403: ('site_access_denied', 'Сайт отказал в доступе (HTTP 403).'),
    429: ('site_rate_limited', 'Сайт ограничил частоту запросов (HTTP 429).'),
}
ACCESS_STATUSES = list(ACCESS_ERRORS)

TRACE_ERRORS = {*TARGET_ERRORS, *ARTICLE_ERRORS, *(code for code, _ in ACCESS_ERRORS.values()),
                'origin_not_allowed', 'navigation_failed',
                'unknown_element', 'missing_value', 'missing_key', 'action_failed', 'human_control',
                'file_unavailable', 'history_empty'}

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
            if outcome.get('http_status') is not None:
                event['http_status'] = outcome['http_status']
            self.revision += 1


def trace_result(event, result):
    if result.get('ok'):
        event.update(status='ok', error='snapshot_unavailable' if result.get('snapshot_error') else None)
        return
    error = result.get('error', {})
    code = error.get('code')
    event.update(status='error', error=code if code in TRACE_ERRORS else 'action_failed')
    if code in TRACE_ERRORS and error.get('http_status') in ACCESS_ERRORS:
        event['http_status'] = error['http_status']


class AgentBrowser:
    def __init__(self, page, allowed_origins, headed=False):
        self.page = page
        self.context = page.context
        self.tabs = {}
        self.denied_pages = {}
        self.dirty_access = set()
        self.pending_tab = None
        self.chooser = None
        self.files_root = None
        self.case_store = None
        self.download_tasks = set()
        self.site_settings = allowed_origins if isinstance(allowed_origins, SiteSettings) else SiteSettings(allowed_origins)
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
        self.running_case = None
        self.running_set = None
        self.name = 'Основная'
        self.session_id = 'main'
        self.activity = Activity()

    def watch_tab(self, page, opener=None):
        tab_id = uuid4().hex[:12]
        self.tabs[tab_id] = page
        ready = False

        def loaded(frame=None):
            nonlocal ready
            if frame is not None and frame != page.main_frame:
                return
            if page in self.denied_pages:
                self.dirty_access.add(page)
            if page == self.page and self.preview is not None:
                self.preview.invalidate()
                self.chooser = None
            if opener is not None and not page.is_closed() and self.allows(page.url):
                if opener == self.page and not ready:
                    self.pending_tab = page
                ready = True
            elif opener is not None and page.url != 'about:blank':
                asyncio.create_task(page.close())
            self.activity.revision += 1

        def closed():
            self.tabs.pop(tab_id, None)
            self.denied_pages.pop(page, None)
            self.dirty_access.discard(page)
            if self.page == page:
                self.recording = None
            self.activity.revision += 1

        page.on('filechooser', lambda chooser: self.capture_chooser(page, chooser))
        page.on('download', lambda download: self.capture_download(page, download))
        page.on('popup', lambda child: self.watch_tab(child, page))
        page.on('framenavigated', loaded)
        page.on('close', closed)
        loaded()

    def access_error(self):
        status = self.denied_pages.get(self.page)
        if status is not None:
            return ActionError(*ACCESS_ERRORS[status], status)

    def update_document_access(self, status):
        if not status:
            return
        if status not in ACCESS_ERRORS:
            if self.denied_pages.pop(self.page, None) is not None:
                self.activity.revision += 1
        elif self.denied_pages.get(self.page) != status:
            self.denied_pages[self.page] = status
            self.activity.revision += 1

    def check_document_access(self, status):
        self.update_document_access(status)
        if denied := self.access_error():
            raise denied

    async def refresh_document_access(self):
        if self.page not in self.dirty_access:
            return
        self.dirty_access.discard(self.page)
        try:
            status = await self.page.evaluate(DOCUMENT_STATUS_SCRIPT)
        except BrowserError:
            if not self.page.is_closed():
                self.dirty_access.add(self.page)
            return
        if self.page not in self.dirty_access:
            self.update_document_access(status)

    def capture_chooser(self, page, chooser):
        if page == self.page and self.allows(page.url):
            self.chooser = chooser
            self.activity.revision += 1

    @property
    def downloads(self):
        return self.files_root / 'downloads' / self.session_id

    def capture_download(self, page, download):
        if self.files_root is None or not self.allows(page.url):
            return
        task = asyncio.create_task(self.finish_download(download))
        self.download_tasks.add(task)
        task.add_done_callback(self.download_tasks.discard)

    async def finish_download(self, download):
        try:
            await save_download(download, self.downloads)
        except (BrowserError, OSError):
            pass
        finally:
            try:
                await download.delete()
            except BrowserError:
                pass
            self.activity.revision += 1

    def allows(self, url):
        return self.site_settings.allows(url)

    def tab_list(self):
        return [{'id': tab_id, 'url': '' if page.url == 'about:blank' or sensitive_url(page.url) else page.url,
                 'active': page == self.page}
                for tab_id, page in self.tabs.items()
                if not page.is_closed() and (page == self.page or self.allows(page.url))]

    def active_tab_id(self):
        return next((tab_id for tab_id, page in self.tabs.items() if page == self.page), None)

    async def select_page(self, page):
        if self.page == page:
            return
        await self.invalidate_snapshot()
        self.snapshot = None
        self.chooser = None
        if self.preview is not None:
            await self.preview.set_page(page)
        self.page = page
        self.viewport_revision += 1
        self.activity.revision += 1

    async def sync_tabs(self):
        pending, self.pending_tab = self.pending_tab, None
        if pending and not pending.is_closed() and self.allows(pending.url):
            await self.select_page(pending)
        elif self.page.is_closed():
            remaining = self.tab_list()
            if remaining:
                await self.select_page(self.tabs[remaining[-1]['id']])

    async def manage_tab(self, tab_id, close):
        await self.sync_tabs()
        page = self.tabs.get(tab_id)
        if page is None or tab_id not in {tab['id'] for tab in self.tab_list()}:
            raise HTTPException(404, 'Вкладка не найдена.')
        if self.recording is not None:
            raise HTTPException(409, 'Перед переключением вкладки завершите запись.')
        if close:
            if len(self.tab_list()) == 1:
                raise HTTPException(409, 'Оставьте хотя бы одну вкладку.')
            await page.close()
            await self.sync_tabs()
        else:
            await self.select_page(page)
            if self.headed:
                await page.bring_to_front()
        return self.tab_list()

    async def set_control(self, owner, embedded=False):
        if owner == 'human' and not embedded:
            await self.page.bring_to_front()
        if self.control_owner != owner:
            await self.invalidate_snapshot()
            if owner == 'agent':
                await self.refresh_document_access()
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
        await self.sync_tabs()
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
        if request.action == 'drag' and request.end is None:
            raise ActionError('missing_endpoint', 'Укажите конечную точку перетаскивания.')
        point = {key: getattr(request, key) * size[dimension] for key, dimension in (('x', 'width'), ('y', 'height'))}
        self.preview.invalidate()
        if request.action == 'click':
            await self.page.mouse.click(point['x'], point['y'])
            self.preview.mark(point)
        elif request.action == 'drag':
            end = {'x': request.end.x * size['width'], 'y': request.end.y * size['height']}
            await self.page.mouse.move(point['x'], point['y'])
            await self.page.mouse.down()
            try:
                await self.page.mouse.move(end['x'], end['y'], steps=8)
            finally:
                await self.page.mouse.up()
            self.preview.mark(end)
        elif request.action == 'scroll':
            await self.page.mouse.move(point['x'], point['y'])
            await self.page.mouse.wheel(0, request.pixels)
        elif request.action == 'text':
            await self.page.keyboard.insert_text(request.value)
        elif request.action == 'press':
            await self.page.keyboard.press(request.key)

    async def close(self):
        if self.targets is not None:
            handles, self.targets = self.targets, None
            try:
                await handles.dispose()
            except BrowserError:
                if not self.page.is_closed():
                    raise

    async def observe(self, query='', offset=0, limit=40, target=None):
        started = perf_counter()
        await self.sync_tabs()
        if self.page.url == 'about:blank':
            await self.navigate(BASE_URL + '/demo')
        await self.close()
        for attempt in range(3):
            try:
                self.dirty_access.discard(self.page)
                bundle = await self.page.evaluate_handle(
                    DOM_SCRIPT, {'query': query, 'offset': offset, 'limit': limit, 'target': target,
                                 'accessStatuses': ACCESS_STATUSES})
                try:
                    state = await bundle.evaluate('result => result.snapshot')
                    self.check_document_access(state.pop('http_status', None))
                    self.targets = await bundle.get_property('targets')
                finally:
                    await bundle.dispose()
                break
            except BrowserError as error:
                if attempt == 2 or 'Execution context was destroyed' not in str(error):
                    raise
                await self.page.wait_for_load_state('domcontentloaded', timeout=1500)
                await self.sync_tabs()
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
        if action.action != 'upload':
            step.pop('file_id', None)
        if action.action != 'click' or not action.shift:
            step.pop('shift', None)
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
        if action.action == 'upload' and self.files_root is not None and action.file_id:
            fixture = file_path(self.files_root / 'uploads', action.file_id)
            if fixture is not None:
                step['file'] = file_reference(fixture)
        if action.action == 'press':
            focused = before['focused']
            if focused is not None and (
                not any(focused.get(field) for field in ('name', 'test_id', 'node', 'row'))
                or (await self.target_observation(focused, limit=0))['total'] != 1
            ):
                if action.key != 'Escape':
                    return None
            else:
                step['before']['focused'] = focused
        return step

    async def recording_effect(self, step, result):
        before = step['before']
        snapshot = result.get('snapshot') or await self.observe()
        route_change = step['action'] == 'back' or step['action'] == 'click' and step.get('target', {}).get('role') == 'link'
        attempts = 26 if route_change else 7
        for attempt in range(attempts):
            if sensitive_url(snapshot['url']):
                return None
            after = page_state(snapshot)
            after['messages'] = new_messages(before, after)
            if 'focused' in before and snapshot['focused'] != {}:
                after['focused'] = snapshot['focused']
            if 'target_state' in before and before['url'] == after['url']:
                state = await self.case_target_state(step['target'])
                if state is not None:
                    after['target_state'] = state
            if (step['action'] not in {'back', 'click', 'press', 'upload'} or after['url'] != before['url'] or
                after['dialog'] != before['dialog'] or after['messages'] or
                ('focused' in after and after['focused'] != before['focused']) or
                ('target_state' in after and after['target_state'] != before.get('target_state')) or attempt == attempts - 1):
                result['snapshot'] = snapshot
                result.pop('snapshot_error', None)
                return after
            await asyncio.sleep(.2)
            snapshot = await self.observe()

    async def act_and_record(self, action):
        recording = self.recording
        if recording is None or recording.get('error'):
            return await self.act(action)
        started = perf_counter()
        step = None
        if self.access_error() is None:
            try:
                step = await self.recording_step(action)
            except (BrowserError, OSError):
                pass
        result = await self.act(action)
        if not result['ok']:
            recording['error'] = 'Шаг завершился ошибкой. Предыдущие шаги сохранены в черновике.'
        elif step is None or len(recording['steps']) >= 200:
            recording['error'] = 'Шаг нельзя надёжно записать. Предыдущие шаги сохранены в черновике.'
        else:
            try:
                after = await self.recording_effect(step, result)
            except BrowserError:
                after = None
            if after is None:
                recording['error'] = 'Контрольное состояние недоступно. Предыдущие шаги сохранены в черновике.'
            else:
                step['after'] = after
                try:
                    if sensitive_step(step):
                        raise ValueError('Конфиденциальное действие исключено из черновика.')
                    recorded = [*recording['steps'], step]
                    page_title = result.get('snapshot', {}).get('title')
                    if self.case_store is not None:
                        self.case_store.save_draft({**recording, 'steps': recorded, 'page_title': page_title})
                    recording['steps'] = recorded
                    recording['page_title'] = page_title
                except ValueError:
                    recording['error'] = 'Конфиденциальное действие исключено из черновика.'
                except OSError:
                    recording['error'] = 'Не удалось сохранить шаг на диске. Предыдущие шаги доступны в черновике.'
        result['elapsed_ms'] = round((perf_counter() - started) * 1000, 1)
        return result

    async def read_article(self, snapshot_id, offset, limit):
        if denied := self.access_error():
            return denied.result()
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
        if not url or not self.allows(url):
            message = ('Во встроенном браузере доступна демостраница Tabrin.' if origin(url) == TABRIN_ORIGIN else
                       'Этот адрес вне списка сессии. Проверьте адрес или добавьте сайт через кнопку «Сайты».')
            raise ActionError('origin_not_allowed', message)
        try:
            self.chooser = None
            response = await self.page.goto(url, wait_until='commit', timeout=10000)
            if response is not None:
                self.dirty_access.discard(self.page)
                self.check_document_access(response.status)
            await self.wait_for_document()
        except BrowserError as exc:
            raise ActionError('navigation_failed', 'Переход не завершился. Проверьте адрес и доступность страницы.') from exc

    async def wait_for_document(self):
        try:
            await self.page.wait_for_load_state('domcontentloaded', timeout=3000)
        except BrowserTimeout:
            if self.page.is_closed() or not self.allows(self.page.url):
                raise

    async def go_back(self):
        before = self.page.url
        self.chooser = None
        response = await self.page.go_back(wait_until='commit', timeout=10000)
        if response is None and self.page.url == before:
            raise ActionError('history_empty', 'Нет предыдущей страницы.')
        if response is not None:
            self.dirty_access.discard(self.page)
            self.check_document_access(response.status)
        await self.wait_for_document()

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
                await self.click_target_point(target, index, point, shift=action.shift)
            elif action.action == 'fill':
                await target.as_element().fill(action.value, timeout=1500)
            elif action.action == 'select':
                await target.as_element().select_option(value=action.value, timeout=1500)
            elif action.action == 'upload':
                await self.upload_to_target(action.file_id, target, index)
        finally:
            await target.dispose()

    async def click_target_point(self, target, index, point, shift=False):
        point = point or await self.targets.evaluate('(targets, index) => targets[index].point()', index)
        if not point:
            raise ActionError('offscreen', TARGET_ERRORS['offscreen'])
        await self.page.mouse.move(point['x'], point['y'])
        check = await self.targets.evaluate('''(targets, [index, point]) => {
            const entry = targets[index], error = entry.validate(point);
            if (error) return {error};
            const rect = entry.el.getBoundingClientRect(), style = getComputedStyle(entry.el);
            return {opensTab: entry.el.closest('a[target]')?.target.toLowerCase() === '_blank',
                position:{x:point.x-rect.left-parseFloat(style.borderLeftWidth),
                y:point.y-rect.top-parseFloat(style.borderTopWidth)}};
        }''', [index, point])
        if check.get('error'):
            code = check['error']
            raise ActionError(code, TARGET_ERRORS[code])
        options = {'position': check['position'], 'timeout': 1500, 'no_wait_after': True}
        if shift:
            options['modifiers'] = ['Shift']
        if check['opensTab']:
            page = self.page
            opened = asyncio.Event()
            on_popup = lambda *args: opened.set()
            page.on('popup', on_popup)
            try:
                await target.as_element().click(**options)
                try:
                    await asyncio.wait_for(opened.wait(), timeout=1.5)
                except asyncio.TimeoutError:
                    pass
            finally:
                page.remove_listener('popup', on_popup)
        else:
            await target.as_element().click(**options)
        if self.preview is not None:
            self.preview.mark(point)

    async def upload_to_target(self, file_id, target, index):
        path = file_path(self.files_root / 'uploads', file_id) if self.files_root and file_id else None
        if path is None:
            raise ActionError('file_unavailable', 'Сначала добавьте тестовый файл в Tabrin.')
        if not self.allows(self.page.url):
            raise ActionError('origin_not_allowed', 'Загрузка доступна на разрешённых сайтах.')
        if await target.evaluate('element => element.matches("input[type=file]")'):
            await target.as_element().set_input_files(path, timeout=1500)
        else:
            async with self.page.expect_file_chooser(timeout=3000) as pending:
                await self.click_target_point(target, index, None)
            chooser = await pending.value
            try:
                await chooser.set_files(path, timeout=1500)
            finally:
                if self.chooser == chooser:
                    self.chooser = None

    async def act(self, action):
        started = perf_counter()
        result = {'ok': False}
        try:
            await self.sync_tabs()
            if action.action == 'navigate':
                await self.navigate(action.url)
            else:
                if self.page in self.dirty_access:
                    await self.refresh_document_access()
                if denied := self.access_error():
                    raise denied
                if self.targets is None or action.snapshot_id != self.snapshot_id:
                    raise ActionError('stale_snapshot', 'Снимок устарел. Повторите выбор по новому снимку.')
                if not await self.targets.evaluate('targets => targets.isCurrent()'):
                    raise ActionError('stale_snapshot', TARGET_ERRORS['stale_snapshot'])
                if action.action in TARGET_ACTIONS:
                    if action.action in {'fill', 'select'} and action.value is None:
                        raise ActionError('missing_value', 'Для этого действия нужно значение value.')
                    await self.use_target(action)
                elif action.action == 'back':
                    await self.go_back()
                elif action.action == 'press':
                    if not action.key:
                        raise ActionError('missing_key', 'Укажите клавишу key.')
                    if not await self.targets.evaluate('targets => targets.focusIsCurrent()'):
                        raise ActionError('stale_snapshot', TARGET_ERRORS['stale_snapshot'])
                    await self.page.keyboard.press(action.key)
                elif action.action == 'scroll':
                    await self.page.evaluate('pixels => window.scrollBy({top:pixels,behavior:"instant"})', action.pixels)
            result['ok'] = True
        except ActionError as exc:
            result = exc.result()
        except BrowserError:
            result['error'] = {'code': 'action_failed', 'message': 'Браузер не подтвердил действие. Сверьте результат и новый снимок перед повтором.'}
        if result.get('error', {}).get('http_status') is None:
            try:
                result['snapshot'] = await self.observe()
            except ActionError as exc:
                result = exc.result()
            except BrowserError:
                result['snapshot_error'] = 'Страница обновляется. Запросите observe отдельно.'
        result['elapsed_ms'] = round((perf_counter() - started) * 1000, 1)
        return result


async def prepare_context(context, site_settings, headed):
    async def route_request(route):
        await (route.continue_() if site_settings.allows(route.request.url) else route.abort())

    await context.route('**/*', route_request)
    if headed:
        await context.add_init_script(POINTER_SCRIPT)


def attach_browser(page, allowed, headed):
    browser = AgentBrowser(page, allowed, headed=headed)
    browser.preview = PagePreview(page)
    browser.watch_tab(page)
    return browser


async def close_browser(browser):
    for task in browser.download_tasks:
        task.cancel()
    await asyncio.gather(*browser.download_tasks, return_exceptions=True)
    await browser.preview.close()
    await browser.close()


@asynccontextmanager
async def lifespan(app):
    defaults = frozenset(filter(None, (origin(value.strip()) for value in os.getenv('AGENT_BROWSER_ORIGINS', '').split(','))))
    site_settings = SiteSettings(defaults)
    headed = os.getenv('AGENT_BROWSER_HEADED') == '1'
    async with async_playwright() as playwright:
        runtime = Path(os.getenv('AGENT_BROWSER_RUNTIME', str(ROOT / '.tmp')))
        runtime.mkdir(parents=True, exist_ok=True)
        context = await playwright.chromium.launch_persistent_context(
            str(runtime / 'browser-profile'), headless=not headed, **BROWSER_OPTIONS,
            executable_path=playwright.chromium.executable_path, args=['--disable-crash-reporter'],
        )
        await prepare_context(context, site_settings, headed)
        if os.getenv('AGENT_BROWSER_KEEP_COOKIES') != '1':
            await context.clear_cookies()
        page = await context.new_page()
        for previous in list(context.pages):
            if previous != page:
                await previous.close()
        browser = attach_browser(page, site_settings, headed)
        browser.files_root = runtime / 'files'
        app.state.browser = browser
        app.state.sessions = {'main': browser}
        app.state.chromium = playwright.chromium
        app.state.extra_browser = None
        app.state.sessions_lock = asyncio.Lock()
        app.state.default_origins = defaults
        app.state.case_store = CaseStore(runtime / 'cases.json')
        browser.case_store = app.state.case_store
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
    if request.url.path in {'/', '/trace'} and getattr(app.state, 'desktop_enabled', False):
        response.headers['X-Frame-Options'] = 'DENY'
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


@app.get('/api/site-settings')
async def get_site_settings(request: Request):
    browser, _ = browser_scope(request)
    return browser.site_settings.snapshot()


@app.patch('/api/site-settings')
async def change_site_settings(request: Request, change: SiteSettingsChange):
    browser, _ = browser_scope(request)
    added = configured_origin(change.add) if change.add is not None else None
    removed = configured_origin(change.remove) if change.remove is not None else None
    if browser.running_case is not None:
        raise HTTPException(409, 'Дождитесь окончания прогона.')
    async with browser.lock:
        await browser.sync_tabs()
        settings = browser.site_settings
        previous = settings.origins, settings.restricted
        settings.origins = settings.origins.copy()
        if removed is not None:
            settings.origins.discard(removed)
        if added is not None:
            settings.origins.add(added)
        if change.restricted is not None:
            settings.restricted = change.restricted
        if not browser.page.is_closed() and browser.page.url != 'about:blank' and not browser.allows(browser.page.url):
            try:
                await browser.invalidate_snapshot()
                browser.snapshot = None
                await browser.navigate(BASE_URL + '/demo')
            except (ActionError, BrowserError) as error:
                settings.origins, settings.restricted = previous
                raise HTTPException(503, 'Не удалось переключиться на демостраницу. Настройки не изменены.') from error
            if browser.recording is not None:
                browser.recording['error'] = 'После смены страницы начните новую запись.'
        browser.activity.revision += 1
        return settings.snapshot()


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
        site_settings = SiteSettings(app.state.default_origins)
        context = await app.state.extra_browser.new_context(**BROWSER_OPTIONS)
        try:
            await prepare_context(context, site_settings, main.headed)
            browser = attach_browser(await context.new_page(), site_settings, main.headed)
            browser.files_root = main.files_root
            browser.case_store = main.case_store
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
            await browser.context.close()
        if len(app.state.sessions) == 1 and app.state.extra_browser is not None:
            await app.state.extra_browser.close()
            app.state.extra_browser = None
    return {'ok': True}


def recording_status(browser):
    recording = browser.recording
    return None if recording is None else {
        'id': recording.get('id'), 'name': recording.get('name'), 'steps': len(recording['steps']), 'error': recording.get('error')
    }


def draft_checkpoint(draft):
    return draft['steps'][-1]['after'] if draft['steps'] else {'url': draft['start_url'], 'dialog': None}


def active_draft(draft_id):
    return next((browser for browser in app.state.sessions.values() if browser.recording and
                 browser.recording['id'] == draft_id and not browser.recording.get('error')), None)


def get_draft_or_404(draft_id):
    store = app.state.case_store
    draft = store.drafts.get(draft_id)
    if draft is None or draft_id in store.cases:
        raise HTTPException(404, 'Черновик не найден.')
    return draft


def clear_recording(draft_id):
    for browser in app.state.sessions.values():
        if browser.recording and browser.recording['id'] == draft_id:
            browser.recording = None


@app.get('/api/workspace')
async def case_workspace():
    store = app.state.case_store
    drafts = sorted(store.drafts.values(), key=lambda draft: draft['updated_at'], reverse=True)
    return {'cases': store.catalog(), 'drafts': [
        {'id': draft['id'], 'name': draft['name'], 'start_url': draft['start_url'], 'steps': len(draft['steps']),
         'active_session': active.session_id if (active := active_draft(draft['id'])) else None}
        for draft in drafts if draft['id'] not in store.cases
    ], 'sets': list(store.sets.values()), 'sessions': [
        {'id': browser.session_id, 'name': browser.name, 'owner': browser.control_owner,
         'recording': recording_status(browser), 'running_case': browser.running_case, 'running_set': browser.running_set}
        for browser in app.state.sessions.values()
    ]}


@app.get('/api/cases')
async def list_cases(request: Request):
    browser, _ = browser_scope(request)
    return {'recording': recording_status(browser), 'cases': app.state.case_store.for_session(browser.session_id)}


@app.get('/api/cases/record')
async def get_recording(request: Request):
    browser, _ = browser_scope(request)
    return {'recording': recording_status(browser)}


@app.post('/api/cases/record')
async def begin_recording(request: Request, body: RecordingName | None = None):
    browser, _ = browser_scope(request)
    async with browser.lock:
        if browser.control_owner == 'human' or browser.recording is not None:
            raise HTTPException(409, 'Верните управление агенту или завершите текущую запись.')
        try:
            state = await browser.observe()
        except ActionError as exc:
            return JSONResponse(exc.result(), status_code=409)
        if sensitive_url(state['url']):
            raise HTTPException(409, 'Запись недоступна на странице с конфиденциальным URL.')
        recording = {'id': uuid4().hex[:12], 'start_url': state['url'], 'steps': [],
                     'name': body.name if body and body.name else 'Черновик', 'author': browser.name,
                     'page_title': state.get('title')}
        try:
            browser.recording = app.state.case_store.save_draft(recording).copy()
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        return {'recording': recording_status(browser), 'snapshot': state}


@app.post('/api/cases/cancel')
async def cancel_recording(request: Request):
    browser, _ = browser_scope(request)
    async with browser.lock:
        if browser.recording is not None:
            app.state.case_store.remove_draft(browser.recording['id'])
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
        case = app.state.case_store.add(body.name, recording, browser.name)
        browser.recording = None
        return case


@app.get('/api/drafts/{draft_id}')
async def get_draft(draft_id: str):
    draft = get_draft_or_404(draft_id)
    return {**draft, 'resume_url': draft_checkpoint(draft)['url']}


@app.post('/api/drafts/{draft_id}/resume')
async def resume_draft(draft_id: str, request: Request):
    browser, _ = browser_scope(request)
    async with browser.lock:
        if browser.control_owner == 'human' or (browser.recording and browser.recording['id'] != draft_id):
            raise HTTPException(409, 'Верните управление агенту и завершите текущую запись.')
        draft = get_draft_or_404(draft_id)
        holder = active_draft(draft_id)
        if holder is not None and holder != browser:
            raise HTTPException(409, 'Черновик уже записывается в другой сессии.')
        checkpoint = draft_checkpoint(draft)
        try:
            await browser.sync_tabs()
            if browser.page.is_closed():
                raise HTTPException(409, 'Откройте браузерную сессию для продолжения.')
            if browser.page.url != checkpoint['url']:
                await browser.navigate(checkpoint['url'])
            state = await browser.observe()
        except ActionError as error:
            raise HTTPException(409, error.message) from error
        if not matches_location(state, checkpoint) or (draft.get('page_title') and state['title'] != draft['page_title']):
            raise HTTPException(409, 'Откройте нужную страницу, войдите при необходимости и восстановите её состояние.')
        if get_draft_or_404(draft_id) is not draft:
            raise HTTPException(409, 'Черновик обновился. Откройте его снова.')
        holder = active_draft(draft_id)
        if holder is not None and holder != browser:
            raise HTTPException(409, 'Черновик уже записывается в другой сессии.')
        clear_recording(draft_id)
        browser.recording = draft.copy()
        return {'recording': recording_status(browser), 'snapshot': state}


@app.post('/api/drafts/{draft_id}/save', status_code=201)
async def save_draft_as_case(draft_id: str, request: Request, body: RecordingName | None = None):
    browser, _ = browser_scope(request)
    async with browser.lock:
        store = app.state.case_store
        if draft_id in store.cases:
            return store.cases[draft_id]
        draft = get_draft_or_404(draft_id)
        holder = active_draft(draft_id)
        if holder is not None and holder != browser:
            raise HTTPException(409, 'Черновик записывается в другой сессии.')
        if not draft['steps']:
            raise HTTPException(409, 'Запишите хотя бы одно действие.')
        name = body.name if body and body.name else draft['name']
        case = store.add(name, draft, draft['author'])
        clear_recording(draft_id)
        return case


@app.delete('/api/drafts/{draft_id}')
async def delete_draft(draft_id: str, request: Request):
    browser, _ = browser_scope(request)
    async with browser.lock:
        holder = active_draft(draft_id)
        if holder is not None and holder != browser:
            raise HTTPException(409, 'Черновик записывается в другой сессии.')
        app.state.case_store.remove_draft(draft_id)
        clear_recording(draft_id)
        return {'ok': True}


@app.get('/api/cases/export')
async def export_cases(request: Request, case_id: list[str] | None = Query(None), set_id: str | None = None):
    browser, _ = browser_scope(request)
    store = app.state.case_store
    selected_set = get_set_or_404(set_id) if set_id is not None else None
    keys = selected_set['case_ids'] if selected_set else (list(dict.fromkeys(case_id)) if case_id else list(store.cases))
    if not keys:
        raise HTTPException(409, 'В списке пока нет тест-кейсов.')
    if any(key not in store.cases for key in keys):
        raise HTTPException(404, 'Один из тест-кейсов не найден.')
    try:
        cases = [exported_case(store.cases[key], browser.files_root / 'uploads') for key in keys]
    except (ValueError, KeyError) as error:
        raise HTTPException(422, 'Проверьте тестовые файлы и конфиденциальные данные в выбранных кейсах.') from error
    bundle = {'format': TRANSFER_FORMAT, 'version': 1, 'demo_url': BASE_URL + '/demo', 'cases': cases}
    if selected_set:
        bundle['case_set'] = {key: selected_set[key] for key in ('name', 'case_ids')}
    return JSONResponse(bundle, headers={'Content-Disposition': 'attachment; filename="tabrin-cases.json"'})


@app.post('/api/cases/import')
async def import_cases(request: Request):
    content = bytearray()
    async for chunk in request.stream():
        content.extend(chunk)
        if len(content) > 50 * 1024 * 1024:
            raise HTTPException(413, 'Файл кейсов превышает 50 МБ.')
    try:
        bundle = CaseBundle.model_validate_json(content)
    except ValidationError as error:
        raise HTTPException(422, 'Файл содержит неподдерживаемые кейсы, поля или конфиденциальные данные.') from error
    return import_bundle(app.state.case_store, bundle, BASE_URL + '/demo')


@app.get('/api/cases/{case_id}')
async def get_case(case_id: str, request: Request):
    browser, _ = browser_scope(request)
    details = app.state.case_store.details(case_id, browser.session_id)
    if details is None:
        raise HTTPException(404, 'Тест-кейс не найден.')
    if browser.files_root is not None:
        _, missing = case_file_bindings(details['steps'], browser.files_root / 'uploads')
        if missing:
            details['missing_files'] = missing
    return details


@app.patch('/api/cases/{case_id}')
async def rename_case(case_id: str, body: Name):
    store = app.state.case_store
    if case_id not in store.cases:
        raise HTTPException(404, 'Тест-кейс не найден.')
    case = store.rename(case_id, body.name)
    return {'id': case['id'], 'name': case['name']}


def matches_location(snapshot, expected):
    return snapshot is not None and snapshot['url'] == expected['url'] and snapshot['dialog'] == expected['dialog'] and (
        'focused' not in expected or snapshot.get('focused') == expected['focused']
    )


async def state_with_target(browser, snapshot, step, expected):
    state = page_state(snapshot)
    if 'focused' in expected and not sensitive_url(snapshot['url']):
        state['focused'] = snapshot.get('focused')
    if 'target_state' in expected and not sensitive_url(snapshot['url']) and snapshot['url'] == expected['url']:
        state['target_state'] = await browser.case_target_state(step['target'])
    return state


async def replay_step(browser, step):
    key = step.get('target')
    action_fields = ('action', 'value', 'key', 'pixels', 'url', 'file_id', 'shift')
    data = {field: step[field] for field in action_fields if field in step}
    expected_before, expected_after = step['before'], step['after']
    started = perf_counter()
    while True:
        snapshot = await browser.observe(target=key, limit=2 if key else 40)
        waiting_for_target = key and snapshot['url'] == expected_before['url'] and (
            snapshot['total'] == 0 or snapshot['total'] == 1 and not snapshot['elements'][0]['actionable']
            and step['action'] != 'reveal'
        )
        timeout = 20 if snapshot.get('loading') else 4.2
        if not waiting_for_target or perf_counter() - started >= timeout:
            break
        await asyncio.sleep(.2)
    before = await state_with_target(browser, snapshot, step, expected_before)
    if not matches_location(snapshot, expected_before) or (
        'target_state' in expected_before and before.get('target_state') != expected_before['target_state']
    ):
        return {'ok': False, 'verdict': 'blocked', 'reason': 'Исходная страница, диалог, фокус или состояние элемента отличаются.',
                'before': before, 'after': before}
    if key and snapshot['total'] != 1:
        reason = ('Страница ещё загружается, цель пока не появилась.' if snapshot.get('loading') and not snapshot['total']
                  else 'Цель отсутствует или неоднозначна.')
        return {'ok': False, 'verdict': 'blocked', 'reason': reason, 'before': before, 'after': before}
    action = Action(**data, snapshot_id=snapshot['snapshot_id'], element=snapshot['elements'][0]['id'] if key else None)
    async with browser.activity.record(action.action, action.element, action.snapshot_id) as event:
        result = await browser.act(action)
        after_snapshot = result.get('snapshot')
        after = None
        attempts = 26 if expected_after['url'] != expected_before['url'] else 11
        for attempt in range(attempts if result['ok'] else 1):
            after = await state_with_target(browser, after_snapshot, step, expected_after) if after_snapshot else None
            if result['ok'] and matches_location(after_snapshot, expected_after) and (
                'target_state' not in expected_after or after.get('target_state') == expected_after['target_state']
            ) and Counter(new_messages(before, after)) >= Counter(expected_after['messages']):
                trace_result(event, {'ok': True})
                verified = bool(expected_after['messages'] or
                                expected_after['url'] != expected_before['url'] or
                                expected_after['dialog'] != expected_before['dialog'] or
                                ('focused' in expected_after and expected_after['focused'] != expected_before.get('focused')) or
                                ('target_state' in expected_after and
                                 expected_after['target_state'] != expected_before.get('target_state')))
                return {'ok': True, 'verified': verified, 'verdict': 'ok' if verified else 'review',
                        'before': before, 'after': after}
            if result['ok'] and after_snapshot and sensitive_url(after_snapshot['url']):
                break
            if result['ok'] and attempt < attempts - 1:
                await asyncio.sleep(.2)
                try:
                    after_snapshot = await browser.observe()
                except ActionError as exc:
                    result = exc.result()
                    break
        if result['ok']:
            event.update(status='error', error='expectation_failed')
        else:
            trace_result(event, result)
        error = result.get('error', {})
        failed = {'ok': False, 'verdict': 'not_ok' if result['ok'] else 'blocked',
                  'reason': error.get('message', 'Результат отличается от сохранённого.'),
                  'before': before, 'after': after}
        if error.get('http_status') is not None:
            failed['error'] = error
        return failed


def evidence_path(run_id, name):
    if not re.fullmatch(r'[0-9a-f]{12}', run_id) or not re.fullmatch(r'[1-9][0-9]{0,2}-(before|after)\.jpg', name):
        return None
    path = app.state.case_store.path.parent / 'case-evidence' / run_id / name
    return path if path.is_file() else None


async def capture_evidence(browser, folder, index, side):
    page = browser.page
    if page.is_closed() or not browser.allows(page.url) or sensitive_url(page.url):
        return None
    if re.search(r'/(?:login|signin|sign-in|authenticate|oauth)(?:[./?#]|$)', urlsplit(page.url).path, re.I):
        return None
    name = f'{index}-{side}.jpg'
    try:
        if sensitive_data(await page.evaluate("() => document.body?.innerText.slice(0, 250000) || ''")):
            return None
        folder.mkdir(parents=True, exist_ok=True)
        mask = page.locator('input:not([type=button],[type=submit],[type=checkbox],[type=radio]),textarea,[contenteditable=true],iframe')
        await page.screenshot(path=str(folder / name), type='jpeg', quality=65, timeout=2500, mask=[mask], mask_color='#e2e8e4')
        return name
    except (BrowserError, OSError):
        return None


@app.post('/api/cases/{case_id}/run')
async def run_case(case_id: str, request: Request, body: RunOptions | None = None):
    browser, activity = browser_scope(request)
    return await execute_case(case_id, browser, activity, body)


async def execute_case(case_id, browser, activity, body, set_run_id=None):
    store = app.state.case_store
    case = store.cases.get(case_id)
    if case is None:
        raise HTTPException(404, 'Тест-кейс не найден.')
    if (sensitive_data(case['name']) or any(sensitive_url(url) for url in case_urls(case)) or
            any(sensitive_step(step) for step in case['steps'])):
        raise HTTPException(409, 'Запишите кейс заново без конфиденциальных данных.')
    roles = body.model_dump() if body else {}
    if sensitive_data(roles):
        raise HTTPException(422, 'В названии стенда или роли есть конфиденциальные данные.')
    if browser.running_case is not None or (browser.running_set and browser.running_set['id'] != set_run_id):
        raise HTTPException(409, 'Во вкладке уже идёт прогон.')
    async with browser.lock:
        if browser.running_case is not None or (browser.running_set and browser.running_set['id'] != set_run_id):
            raise HTTPException(409, 'Во вкладке уже идёт прогон.')
        if browser.control_owner == 'human' or browser.recording is not None:
            raise HTTPException(409, 'Для прогона завершите запись и верните управление агенту.')
        bindings, missing = case_file_bindings(case['steps'], browser.files_root / 'uploads')
        browser.running_case = {'id': case_id, 'name': case['name'], 'step': 0, 'total': len(case['steps'])}
        try:
            start = perf_counter()
            started_ms = round(time() * 1000)
            results = []
            run_id = uuid4().hex[:12]
            folder = store.path.parent / 'case-evidence' / run_id
            previous_files = {file['id'] for file in downloads_in(browser.downloads)}
            artifacts = []
            async with activity.record('replay') as event:
                try:
                    if missing:
                        raise ActionError('file_unavailable', 'Загрузите тестовые файлы: ' + ', '.join(missing) + '.')
                    await browser.navigate(case['start_url'])
                    for index, step in enumerate(case['steps'], 1):
                        browser.running_case['step'] = index
                        if step['action'] == 'upload':
                            step = {**step, 'file_id': bindings[step['file_id']]}
                        before = await capture_evidence(browser, folder, index, 'before')
                        result = await replay_step(browser, step)
                        after = await capture_evidence(browser, folder, index, 'after')
                        result['frames'] = {key: value for key, value in (('before', before), ('after', after)) if value}
                        for side in ('before', 'after'):
                            if sensitive_data(result.get(side)):
                                result[side] = None
                        if browser.download_tasks:
                            await asyncio.wait(tuple(browser.download_tasks), timeout=3)
                        for file in downloads_in(browser.downloads):
                            if file['id'] not in previous_files and not sensitive_data(file['name']):
                                previous_files.add(file['id'])
                                artifacts.append({**file, 'step': index,
                                    'url': f"/api/cases/{case_id}/runs/{run_id}/files/{file['id']}"})
                        results.append({'index': index, **result})
                        if not result['ok']:
                            break
                except (ActionError, BrowserError) as error:
                    failed = {'index': len(results) + 1, 'ok': False, 'verdict': 'blocked',
                              'reason': getattr(error, 'message', 'Страница стала недоступна.')}
                    if isinstance(error, ActionError):
                        failed['error'] = error.result()['error']
                    results.append(failed)
                ok = len(results) == len(case['steps']) and all(step['ok'] for step in results)
                verdict = ('ok' if any(step.get('verified') for step in results) else 'review') if ok else results[-1]['verdict']
                stand = origin(case['start_url'])
                run = {'id': run_id, 'at': started_ms // 1000, 'started_ms': started_ms, 'ok': ok, 'steps': results,
                       'verdict': verdict, 'duration_ms': round((perf_counter() - start) * 1000),
                       'stand': roles.get('stand') or (origin_url(stand) if stand is not None else None), 'role': roles.get('role'),
                       'revision': sha256(case_contents(case).encode('utf-8')).hexdigest()[:12],
                       'case': {key: case[key] for key in ('id', 'name', 'start_url', 'steps')},
                       'artifacts': artifacts,
                       'session_id': browser.session_id, 'session_name': browser.name}
                if not ok and (failure_frame := results[-1].get('frames', {}).get('after')):
                    run['screenshot'] = f'/api/case-evidence/{run_id}/{failure_frame}'
                store.remember(case_id, browser.session_id, run)
                if results and results[-1].get('error'):
                    trace_result(event, results[-1])
                else:
                    event.update(status='ok' if ok else 'error', error=None if ok else 'case_failed')
            return run
        finally:
            browser.running_case = None


def get_run_or_404(case_id, run_id):
    store = app.state.case_store
    run = store.run_details(case_id, run_id)
    if run is None:
        raise HTTPException(404, 'Прогон не найден.')
    return run


@app.get('/api/cases/{case_id}/runs')
async def list_case_runs(case_id: str):
    history = app.state.case_store.history(case_id)
    if history is None:
        raise HTTPException(404, 'Тест-кейс не найден.')
    return {'runs': history}


@app.get('/api/cases/{case_id}/runs/{run_id}')
async def case_run_details(case_id: str, run_id: str):
    return get_run_or_404(case_id, run_id)


@app.patch('/api/cases/{case_id}/runs/{run_id}/assessment')
async def case_run_assessment(case_id: str, run_id: str, body: RunAssessment):
    run = get_run_or_404(case_id, run_id)
    if sensitive_data(body.reason) or not any(step['index'] == body.step for step in run['steps']):
        raise HTTPException(422, 'Укажите шаг прогона и пояснение без конфиденциальных данных.')
    return app.state.case_store.assess(case_id, run_id, body.actor, body.model_dump(exclude={'actor'}))


@app.get('/api/cases/{case_id}/runs/{run_id}/report')
async def case_run_report(case_id: str, run_id: str, format: Literal['html', 'json', 'pdf'] = 'html'):
    run = get_run_or_404(case_id, run_id)
    case = app.state.case_store.cases[case_id]
    filename = 'tabrin-run-' + run_id
    if format == 'json':
        return JSONResponse(run, headers={'Content-Disposition': f'attachment; filename="{filename}.json"'})
    document = report_html(case, run, evidence_path)
    if format == 'html':
        return Response(document, media_type='text/html', headers={'Content-Security-Policy': "default-src 'none'; img-src data:; style-src 'unsafe-inline'"})
    return await pdf_report(document, filename)


async def pdf_report(document, filename):
    chromium = app.state.chromium
    browser = await chromium.launch(headless=True, executable_path=chromium.executable_path, args=['--disable-crash-reporter'])
    try:
        page = await browser.new_page()
        await page.set_content(document, wait_until='load')
        pdf = await page.pdf(prefer_css_page_size=True, print_background=True)
    finally:
        await browser.close()
    return Response(pdf, media_type='application/pdf', headers={'Content-Disposition': f'attachment; filename="{filename}.pdf"'})


def get_set_or_404(set_id):
    item = app.state.case_store.sets.get(set_id)
    if item is None:
        raise HTTPException(404, 'Набор не найден.')
    return item


def save_case_set(body, set_id=None):
    store = app.state.case_store
    if any(key not in store.cases for key in body.case_ids):
        raise HTTPException(404, 'Один из тест-кейсов не найден.')
    return store.save_set(body.name, body.case_ids, set_id)


@app.post('/api/case-sets', status_code=201)
async def create_case_set(body: CaseSet):
    return save_case_set(body)


@app.patch('/api/case-sets/{set_id}')
async def update_case_set(set_id: str, body: CaseSet):
    get_set_or_404(set_id)
    return save_case_set(body, set_id)


@app.get('/api/case-sets/{set_id}/runs')
async def list_set_runs(set_id: str):
    get_set_or_404(set_id)
    return {'runs': app.state.case_store.set_runs(set_id)}


@app.post('/api/case-sets/{set_id}/run')
async def run_case_set(set_id: str, request: Request, body: RunOptions | None = None):
    item = get_set_or_404(set_id)
    browser, activity = browser_scope(request)
    if browser.running_set or browser.running_case or browser.recording or browser.control_owner != 'agent':
        raise HTTPException(409, 'Выберите свободную сессию под управлением агента.')
    store = app.state.case_store
    previous = store.set_runs(set_id)
    previous_states = {case['case_id']: case['verdict'] for case in previous[0]['cases']} if previous else {}
    started_ms = round(time() * 1000)
    started = perf_counter()
    run = {'id': uuid4().hex[:12], 'set_id': set_id, 'name': item['name'], 'at': started_ms // 1000,
           'started_ms': started_ms, 'verdict': 'review', 'duration_ms': 0, 'cases': []}
    browser.running_set = {'id': run['id'], 'name': item['name'], 'total': len(item['case_ids']), 'index': 0}
    try:
        for index, key in enumerate(item['case_ids'], 1):
            browser.running_set['index'] = index
            name = store.cases[key]['name']
            try:
                result = await execute_case(key, browser, activity, body, run['id'])
                entry = {'run_id': result['id'], 'verdict': result['verdict'], 'duration_ms': result['duration_ms']}
            except HTTPException as error:
                entry = {'verdict': 'blocked', 'reason': error.detail, 'duration_ms': 0}
            run['cases'].append(dict(entry, case_id=key, name=name, previous_verdict=previous_states.get(key)))
        outcomes = {case['verdict'] for case in run['cases']}
        run['verdict'] = next((state for state in ('not_ok', 'blocked', 'review') if state in outcomes), 'ok')
        return run
    finally:
        run['duration_ms'] = round((perf_counter() - started) * 1000)
        browser.running_set = None
        store.remember_set_run(set_id, run)


@app.get('/api/case-sets/{set_id}/runs/{run_id}/report')
async def case_set_report(set_id: str, run_id: str, format: Literal['html', 'json', 'pdf'] = 'html'):
    get_set_or_404(set_id)
    store = app.state.case_store
    run = store.set_run(set_id, run_id)
    if run is None:
        raise HTTPException(404, 'Прогон набора не найден.')
    cases = [(entry, store.run_details(entry['case_id'], entry['run_id']) if entry.get('run_id') else None)
             for entry in run['cases']]
    filename = 'tabrin-set-run-' + run_id
    if format == 'json':
        return JSONResponse({**run, 'details': [detail for _, detail in cases if detail]},
                            headers={'Content-Disposition': f'attachment; filename="{filename}.json"'})
    document = set_report_html(run, cases, evidence_path)
    if format == 'html':
        return Response(document, media_type='text/html', headers={'Content-Security-Policy': "default-src 'none'; img-src data:; style-src 'unsafe-inline'"})
    return await pdf_report(document, filename)


@app.get('/api/cases/{case_id}/runs/{run_id}/files/{file_id}')
async def case_run_file(case_id: str, run_id: str, file_id: str):
    run = get_run_or_404(case_id, run_id)
    if not re.fullmatch(r'main|[0-9a-f]{12}', run.get('session_id', '')) or not any(
        item['id'] == file_id for item in run.get('artifacts', [])
    ):
        raise HTTPException(404, 'Файл прогона не найден.')
    folder = app.state.case_store.path.parent / 'files' / 'downloads' / run['session_id']
    path = file_path(folder, file_id)
    if path is None:
        raise HTTPException(404, 'Файл прогона не найден.')
    return FileResponse(path, filename=path.name, media_type='application/octet-stream')


@app.get('/api/case-evidence/{run_id}/{name}')
async def case_evidence(run_id: str, name: str):
    path = evidence_path(run_id, name)
    if path is None:
        raise HTTPException(404, 'Кадр прогона не найден.')
    return FileResponse(path, media_type='image/jpeg', headers={'X-Content-Type-Options': 'nosniff'})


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
    if isinstance(browser, AgentBrowser) and not browser.lock.locked() and (
        browser.pending_tab or browser.page.is_closed() or browser.page in browser.dirty_access
    ):
        async with browser.lock:
            await browser.sync_tabs()
            await browser.refresh_document_access()
    if revision == activity.revision:
        return Response(status_code=204)
    denied = browser.access_error() if isinstance(browser, AgentBrowser) else None
    return {'revision': activity.revision, 'events': list(activity.events),
            'control': {'owner': browser.control_owner, 'headed': browser.headed},
            'tabs': browser.tab_list() if isinstance(browser, AgentBrowser) else [],
            'site_settings_available': isinstance(browser, AgentBrowser),
            'desktop_enabled': getattr(app.state, 'desktop_enabled', False),
            'access_error': denied.result()['error'] if denied else None,
            'file_picker': isinstance(browser, AgentBrowser) and browser.control_owner == 'human' and browser.chooser is not None,
            'page_url': browser.page.url if browser.page.url != 'about:blank' else ''}


@app.get('/api/tabs')
async def list_tabs(request: Request):
    browser, _ = browser_scope(request)
    if not browser.lock.locked():
        async with browser.lock:
            await browser.sync_tabs()
    return browser.tab_list()


@app.get('/api/files')
async def list_files(request: Request):
    browser, _ = browser_scope(request)
    return {'chooser': browser.control_owner == 'human' and browser.chooser is not None,
            'downloads': downloads_in(browser.downloads)}


@app.post('/api/files/uploads', status_code=201)
async def upload_file(request: Request, name: str = Query(min_length=1, max_length=180), choose: bool = False):
    browser, _ = browser_scope(request)
    chooser = browser.chooser if choose and browser.control_owner == 'human' else None
    if choose and chooser is None:
        raise HTTPException(409, 'Сначала откройте выбор файла на сайте.')
    folder = browser.files_root / 'uploads'
    info = await register_upload(request, folder, name)
    if chooser is not None:
        async with browser.lock:
            await browser.sync_tabs()
            if browser.control_owner != 'human' or browser.chooser != chooser or not browser.allows(browser.page.url):
                raise HTTPException(409, 'Окно выбора файла изменилось.')
            try:
                await chooser.set_files(file_path(folder, info['id']), timeout=1500)
            except BrowserError as error:
                raise HTTPException(409, 'Сайт больше не принимает файл.') from error
            finally:
                browser.chooser = None
                browser.activity.revision += 1
    return info


@app.get('/api/files/downloads/{file_id}')
async def get_download(request: Request, file_id: str):
    browser, _ = browser_scope(request)
    path = file_path(browser.downloads, file_id)
    if path is None:
        raise HTTPException(404, 'Скачанный файл не найден.')
    return FileResponse(path, filename=path.name, media_type='application/octet-stream',
                        headers={'X-Content-Type-Options': 'nosniff'})


@app.post('/api/tabs/{tab_id}/select')
async def select_tab(request: Request, tab_id: str):
    browser, _ = browser_scope(request)
    if browser.running_case is not None:
        raise HTTPException(409, 'Дождитесь окончания прогона.')
    async with browser.lock:
        return await browser.manage_tab(tab_id, close=False)


@app.delete('/api/tabs/{tab_id}')
async def close_tab(request: Request, tab_id: str):
    browser, _ = browser_scope(request)
    if browser.running_case is not None:
        raise HTTPException(409, 'Дождитесь окончания прогона.')
    async with browser.lock:
        return await browser.manage_tab(tab_id, close=True)


@app.post('/api/control')
async def control(request: Request, change: Control):
    browser, activity = browser_scope(request)
    async with browser.lock:
        await browser.sync_tabs()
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
    if isinstance(browser, AgentBrowser) and not browser.lock.locked() and (browser.pending_tab or browser.page.is_closed()):
        async with browser.lock:
            await browser.sync_tabs()
    if browser.page.is_closed():
        return JSONResponse(BROWSER_CLOSED, status_code=409)
    try:
        if browser.page.url == 'about:blank':
            async with browser.lock:
                if browser.page.url == 'about:blank':
                    await browser.navigate(BASE_URL + '/demo')
        tab_id = browser.active_tab_id() if isinstance(browser, AgentBrowser) else None
        data = await browser.preview.read(after)
        if isinstance(browser, AgentBrowser) and tab_id != browser.active_tab_id():
            return JSONResponse({'detail': 'Вкладка переключилась. Запрашиваю следующий кадр.'}, status_code=503)
        data['tab_id'] = tab_id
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


@app.post('/api/preview/navigate')
async def preview_navigate(request: Request, address: NavigationAddress):
    browser, activity = browser_scope(request)
    async with browser.lock:
        await browser.sync_tabs()
        if browser.page.is_closed():
            return BROWSER_CLOSED
        if browser.control_owner != 'human':
            return ActionError('agent_control', 'Сначала возьмите управление.').result()
        async with activity.record('navigate') as event:
            try:
                await browser.navigate(address.url)
                result = {'ok': True}
            except ActionError as error:
                result = error.result()
            trace_result(event, result)
            return result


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
        if isinstance(browser, AgentBrowser):
            await browser.sync_tabs()
        if browser.page.is_closed():
            return JSONResponse(BROWSER_CLOSED, status_code=409)
        if browser.control_owner == 'human':
            return JSONResponse(HUMAN_CONTROL, status_code=409)
        async with activity.record('observe') as event:
            try:
                result = await browser.observe(query, offset, limit)
            except ActionError as exc:
                denied = exc.result()
                trace_result(event, denied)
                return JSONResponse(denied, status_code=409)
            except BrowserError:
                event.update(status='error', error='navigation_failed')
                return JSONResponse({'detail': 'Страница обновляется. Повторите наблюдение.'}, status_code=503)
            trace_result(event, {'ok': True})
            return result


@app.post('/api/act')
async def act(request: Request, action: Action):
    browser, activity = browser_scope(request)
    async with browser.lock:
        if isinstance(browser, AgentBrowser):
            await browser.sync_tabs()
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
