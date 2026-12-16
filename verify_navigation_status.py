import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import urlsplit

import httpx
from playwright.async_api import async_playwright

from app import BASE_URL, Action, PreviewInput, app, attach_browser, close_browser, origin
from verify_preview import fresh


SITE = 'https://tabrin.test'
DENIED = 'site_access_denied'
FORBIDDEN = '<button id="manual">Manual control</button><div id="section">Forbidden</div>'


class RedirectFixture(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        path = urlsplit(self.path).path
        if path in {'/to-denied', '/to-ready'}:
            self.send_response(307)
            self.send_header('Location', path.removeprefix('/to-'))
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        status, body = {
            '/denied': (403, FORBIDDEN),
            '/ready': (200, '<button>Ready</button>'),
        }.get(path, (204, ''))
        content = body.encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(content)))
        self.end_headers()
        if content:
            self.wfile.write(content)


def assert_status(result, status, code=DENIED):
    assert result['ok'] is False, result
    assert result['error']['code'] == code and result['error']['http_status'] == status, result


def assert_opened(result, url):
    assert result['ok'] and result['snapshot']['url'] == url, result


async def navigate(browser, url):
    return await browser.act(Action(action='navigate', url=url))


async def press(browser):
    snapshot = await browser.observe()
    return await browser.act(Action(action='press', key='Tab', snapshot_id=snapshot['snapshot_id']))


async def press_blocked(browser):
    return await browser.act(Action(action='press', key='Tab', snapshot_id=1))


async def click(browser, name):
    snapshot = await browser.observe(query=name)
    target, = [item for item in snapshot['elements'] if item['name'] == name]
    return await browser.act(Action(action='click', snapshot_id=snapshot['snapshot_id'], element=target['id']))


async def verify_navigation(browser, page, server):
    refused = await navigate(browser, server + '/to-denied')
    assert_status(refused, 403)
    assert page.url == server + '/denied', page.url
    blocked = await press_blocked(browser)
    assert_status(blocked, 403)
    assert blocked['error'] == refused['error'], blocked

    await browser.set_control('human', embedded=True)
    frame = await fresh(browser.preview)
    await browser.manual_input(PreviewInput(action='press', key='Tab', frame_id=frame['id']))
    assert await page.evaluate('document.activeElement.id') == 'manual'
    await browser.set_control('agent', embedded=True)
    assert_status(await press_blocked(browser), 403)

    ready = await navigate(browser, server + '/to-ready')
    assert_opened(ready, server + '/ready')
    assert_opened(await press(browser), server + '/ready')
    snapshot = await browser.observe()
    back = await browser.act(Action(action='back', snapshot_id=snapshot['snapshot_id']))
    assert_status(back, 403)
    assert page.url == server + '/denied', page.url

    await navigate(browser, server + '/denied#section')
    assert page.url == server + '/denied#section', page.url
    assert_status(await press_blocked(browser), 403)


async def verify_subresources(browser, page):
    paths = {SITE + path for path in ('/frame', '/image', '/fetch')}
    received = set()
    seen = asyncio.Event()

    def remember(response):
        if response.url in paths and response.status == 403:
            received.add(response.url)
        if received == paths:
            seen.set()

    page.on('response', remember)
    try:
        assert_opened(await navigate(browser, SITE + '/resources'), SITE + '/resources')
        await asyncio.wait_for(seen.wait(), timeout=5)
        assert_opened(await press(browser), SITE + '/resources')
    finally:
        page.remove_listener('response', remember)


async def verify_tabs(browser):
    start = SITE + '/start'
    assert_opened(await navigate(browser, start), start)
    assert_status(await click(browser, 'Denied link'), 403)
    assert_opened(await navigate(browser, start), start)

    deny_popup = await click(browser, 'Denied popup')
    assert_status(deny_popup, 403)
    parent, popup = browser.tab_list()
    assert parent['url'] == start and popup['url'] == SITE + '/denied', (parent, popup)
    await browser.manage_tab(parent['id'], close=False)
    assert_opened(await press(browser), start)
    await browser.manage_tab(popup['id'], close=False)
    assert_status(await press_blocked(browser), 403)
    await browser.manage_tab(popup['id'], close=True)
    assert_opened(await press(browser), start)


async def verify_pending_navigation(browser, page, requested, release):
    pending = asyncio.create_task(click(browser, 'Slow link'))
    try:
        await asyncio.wait_for(requested.wait(), timeout=5)
        done, _ = await asyncio.wait({pending}, timeout=.25)
        assert not done, pending.result() if done else None
        release.set()
        assert_status(await pending, 403)
        assert page.url == SITE + '/slow', page.url
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)

    assert_opened(await navigate(browser, SITE + '/start'), SITE + '/start')
    async with page.expect_event('requestfailed', lambda request: request.url == SITE + '/cancelled', timeout=5000):
        cancelled = await click(browser, 'Cancelled link')
    assert cancelled.get('error', {}).get('code') not in {DENIED, 'site_rate_limited'}, cancelled
    assert_opened(await press(browser), SITE + '/start')


async def verify_unreported_status(client, page):
    response = await client.post('/api/act', json={'action': 'navigate', 'url': SITE + '/unreported-denied'})
    response.raise_for_status()
    refused = response.json()
    assert_status(refused, 403)
    await page.wait_for_function("performance.getEntriesByType('navigation').length === 0", timeout=5000)

    response = await client.get('/api/observe')
    assert response.status_code == 409, response.text
    assert response.json()['error'] == refused['error'], response.text

    response = await client.post('/api/act', json={'action': 'press', 'key': 'Tab', 'snapshot_id': 1})
    response.raise_for_status()
    assert response.json()['error'] == refused['error'], response.text


async def verify_manual_recovery(client, page):
    response = await client.post('/api/act', json={'action': 'navigate', 'url': SITE + '/denied'})
    response.raise_for_status()
    refused = response.json()
    assert_status(refused, 403)

    control = await client.post('/api/control', json={'owner': 'human', 'embedded': True})
    control.raise_for_status()
    assert control.json()['owner'] == 'human', control.text
    await page.evaluate("history.pushState({}, '', '/recovered')")

    response = await client.get('/api/trace')
    response.raise_for_status()
    trace = response.json()
    assert trace['page_url'] == SITE + '/recovered', trace
    assert trace['access_error'] == refused['error'], trace

    reloaded = await page.reload()
    assert reloaded is not None and reloaded.status == 200 and page.url == SITE + '/recovered'
    response = await client.get('/api/trace', params={'revision': trace['revision']})
    assert response.status_code == 200, response.status_code
    assert response.json()['access_error'] is None, response.text


async def verify_api(browser, page):
    app.state.browser = browser
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL) as client:
        response = await client.post('/api/act', json={'action': 'navigate', 'url': SITE + '/limited'})
        response.raise_for_status()
        refused = response.json()
        assert_status(refused, 429, 'site_rate_limited')

        response = await client.get('/api/observe')
        assert response.status_code == 409, response.text
        assert response.json()['error'] == refused['error'], response.text

        response = await client.get('/api/trace')
        response.raise_for_status()
        trace = response.json()
        assert trace['events'][-1]['http_status'] == 429, trace
        assert trace['access_error'] == refused['error'], trace

        response = await client.post('/api/act', json={'action': 'navigate', 'url': SITE + '/start'})
        response.raise_for_status()
        assert_opened(response.json(), SITE + '/start')
        response = await client.get('/api/trace')
        response.raise_for_status()
        assert response.json()['access_error'] is None, response.text

        await verify_unreported_status(client, page)
        await verify_manual_recovery(client, page)


async def verify(context, server):
    requested, release = asyncio.Event(), asyncio.Event()
    start = (f'<a href="{server}/to-denied">Denied link</a>'
             '<a href="/denied" target="_blank">Denied popup</a>'
             '<a href="/slow">Slow link</a>'
             '<a href="/cancelled">Cancelled link</a>')
    resources = ('<button>Ready</button><iframe src="/frame"></iframe><img src="/image">'
                 '<script>fetch("/fetch")</script>')

    async def fixture(route):
        url = route.request.url
        if url.startswith(server + '/'):
            await route.continue_()
            return
        if not url.startswith(SITE + '/'):
            await route.abort()
            return
        path = urlsplit(url).path
        if path == '/cancelled':
            await route.abort('aborted')
            return
        if path == '/slow':
            requested.set()
            await release.wait()
        status, body = {
            '/start': (200, start),
            '/resources': (200, resources),
            '/denied': (403, FORBIDDEN),
            '/unreported-denied': (403, FORBIDDEN + '<script>performance.getEntriesByType = () => []</script>'),
            '/recovered': (200, '<button>Recovered</button>'),
            '/slow': (403, FORBIDDEN),
            '/frame': (403, FORBIDDEN),
            '/image': (403, ''),
            '/fetch': (403, ''),
            '/limited': (429, '<h1>Too many requests</h1>'),
        }.get(path, (204, ''))
        await route.fulfill(status=status, content_type='text/html; charset=utf-8', body=body)

    await context.route('**/*', fixture)
    page = await context.new_page()
    browser = attach_browser(page, {origin(SITE), origin(server)}, False)
    try:
        await verify_navigation(browser, page, server)
        await verify_subresources(browser, page)
        await verify_tabs(browser)
        await verify_pending_navigation(browser, page, requested, release)
        await verify_api(browser, page)
    finally:
        await close_browser(browser)


async def main():
    with ThreadingHTTPServer(('127.0.0.1', 0), RedirectFixture) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .05})
        thread.start()
        try:
            async with async_playwright() as playwright:
                chromium = await playwright.chromium.launch(executable_path=playwright.chromium.executable_path,
                                                            args=['--disable-crash-reporter'])
                try:
                    context = await chromium.new_context(service_workers='block')
                    await verify(context, f'http://127.0.0.1:{server.server_port}')
                finally:
                    await chromium.close()
        finally:
            server.shutdown()
            thread.join()
    print('Redirects, HTTP 403 and 429, subresources, popup, history, manual input, delayed and cancelled navigation, API reporting, hidden timing and manual recovery verified.')


if __name__ == '__main__':
    asyncio.run(main())
