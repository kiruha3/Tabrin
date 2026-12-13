import asyncio

from playwright.async_api import async_playwright

from app import Action, attach_browser, close_browser, origin, replay_step
from cases import target_key


SITE = 'https://tabrin.test'
SELECT_ROW = 'Нажмите ПРОБЕЛ, чтобы выбрать эту строку'
DESELECT_ROW = 'Нажмите ПРОБЕЛ, чтобы отменить выбор этой строки'


async def verify(context):
    release_script = asyncio.Event()
    detail_requests = 0

    async def fixture(route):
        nonlocal detail_requests
        path = route.request.url.removeprefix(SITE)
        if path == '/detail':
            detail_requests += 1
            await asyncio.sleep(2.5)
        if path == '/deferred.js':
            await release_script.wait()
            await route.fulfill(content_type='application/javascript', body='')
            return
        body = {
            '/grid': f'<div role="row" aria-label="{SELECT_ROW}"><div col-id="name"><a href="/detail">Details</a></div></div>'
                     '<button onclick="this.textContent=event.shiftKey ? \'Range selected\' : \'Single selected\'">Select range</button>',
            '/detail': '<h1>Loaded details</h1>',
            '/deferred': '<script defer src="/deferred.js"></script><button>Ready control</button>',
            '/slow-grid': '''<div id="grid" aria-busy="true">Loading rows</div><output></output>
                <script>
                    setTimeout(() => {
                        grid.setAttribute('aria-busy', 'false');
                        grid.replaceChildren();
                        const button = document.createElement('button');
                        button.textContent = 'Open row';
                        button.onclick = () => document.querySelector('output').textContent = 'Row opened';
                        grid.append(button);
                    }, 5500);
                </script>''',
        }[path]
        await route.fulfill(content_type='text/html; charset=utf-8', body=body)

    await context.route(SITE + '/**', fixture)
    page = await context.new_page()
    await page.goto(SITE + '/grid')
    browser = attach_browser(page, {origin(SITE)}, False)
    try:
        before = await browser.observe()
        key = target_key(before['elements'][0])
        assert key['row'] == 'Details', key
        await page.locator('[role=row]').evaluate('(row, label) => row.setAttribute("aria-label", label)', DESELECT_ROW)
        before = await browser.observe(target={**key, 'row': SELECT_ROW})
        assert before['total'] == 1, before
        clicked = await browser.act(Action(action='click', snapshot_id=before['snapshot_id'], element='e1'))
        await page.wait_for_url(SITE + '/detail')
        assert clicked['ok'], clicked
        assert detail_requests == 1
        state = await browser.observe()
        back = await browser.act(Action(action='back', snapshot_id=state['snapshot_id']))
        assert back['ok'] and back['snapshot']['url'] == SITE + '/grid', back
        state = await browser.observe(query='Select range')
        selection = await browser.act(Action(action='click', snapshot_id=state['snapshot_id'], element='e1', shift=True))
        assert any(item['name'] == 'Range selected' for item in selection['snapshot']['elements']), selection

        opened = await browser.act(Action(action='navigate', url=SITE + '/deferred'))
        assert opened['ok'] and opened['snapshot']['url'] == SITE + '/deferred', opened
        assert [item['name'] for item in opened['snapshot']['elements']] == ['Ready control']
        release_script.set()

        grid = SITE + '/slow-grid'
        await browser.navigate(grid)
        result = await replay_step(browser, {
            'action': 'click',
            'target': {'role': 'button', 'name': 'Open row'},
            'before': {'url': grid, 'dialog': None, 'messages': []},
            'after': {'url': grid, 'dialog': None, 'messages': ['Row opened']},
        })
        assert result['ok'] and result['verified'], result
    finally:
        release_script.set()
        await close_browser(browser)


async def main():
    async with async_playwright() as playwright:
        chromium = await playwright.chromium.launch(executable_path=playwright.chromium.executable_path)
        try:
            await verify(await chromium.new_context())
        finally:
            await chromium.close()
    print('Slow link clicked once, committed page observed, legacy row resolved and loading grid replayed.')


if __name__ == '__main__':
    asyncio.run(main())
