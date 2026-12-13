import asyncio

from playwright.async_api import async_playwright

from app import Action, attach_browser, close_browser, origin
from verify_preview import fresh


SITE = 'https://tabrin.test'


async def fixture(route):
    body = ('<a href="/child" target="_blank">Open PDF</a>' if route.request.url == SITE + '/grid'
            else '<h1>PDF editor</h1><button>Apply</button>')
    await route.fulfill(content_type='text/html', body=body)


async def verify(context):
    await context.route(SITE + '/**', fixture)
    page = await context.new_page()
    await page.goto(SITE + '/grid')
    browser = attach_browser(page, {origin(SITE)}, False)
    try:
        before = await browser.observe()
        old_frame = await fresh(browser.preview)
        result = await browser.act(Action(action='click', snapshot_id=before['snapshot_id'], element='e1'))
        assert result['ok'] and result['snapshot']['url'] == SITE + '/child', result
        assert len(context.pages) == 2
        frame = await fresh(browser.preview, old_frame['id'])
        assert frame['url'] == SITE + '/child'
        assert (await browser.act(Action(action='click', snapshot_id=before['snapshot_id'], element='e1')))['error']['code'] == 'stale_snapshot'
        first, second = browser.tab_list()
        assert not first['active'] and second['active']
        await browser.manage_tab(first['id'], close=False)
        assert (await browser.observe())['url'] == SITE + '/grid'
        await browser.manage_tab(second['id'], close=True)
        assert len(browser.tab_list()) == 1 and len(context.pages) == 1
    finally:
        await close_browser(browser)


async def main():
    async with async_playwright() as playwright:
        chromium = await playwright.chromium.launch(executable_path=playwright.chromium.executable_path)
        try:
            await verify(await chromium.new_context())
        finally:
            await chromium.close()
    print('New tab, stale snapshot, continued frame sequence, switching and closing verified.')


if __name__ == '__main__':
    asyncio.run(main())
