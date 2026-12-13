import asyncio
from pathlib import Path

from playwright.async_api import async_playwright

from app import AgentBrowser, ActionError, PreviewInput, Viewport
from preview import PagePreview


async def fresh(preview, after=0):
    for _ in range(50):
        state = await preview.read(after)
        if state['frame']:
            return state['frame']
        await asyncio.sleep(.075)
    raise AssertionError('No fresh frame')


async def verify(browser, page):
    await page.goto('data:text/html,preview')
    await page.set_content('''<style>button{position:absolute;left:25%;top:25%;width:80px;height:40px}</style>
      <button onclick="this.textContent='Нажато';window.hits=(window.hits||0)+1">Цель</button>
      <script>
        document.addEventListener('pointerdown', e => window.down = [e.clientX, e.clientY]);
        document.addEventListener('pointerup', e => window.up = [e.clientX, e.clientY]);
      </script>''')
    preview = browser.preview = PagePreview(page)
    try:
        snapshot = await browser.observe()
        assert not preview.active and 'frame' not in snapshot
        frame = await fresh(preview)
        assert frame['image'] and frame['width'] == 900 and frame['height'] == 650
        assert browser.snapshot_id == snapshot['snapshot_id']
        await browser.set_control('human', embedded=True)
        frame = await fresh(preview)
        await browser.manual_input(PreviewInput(action='click', frame_id=frame['id'], x=.28, y=.28))
        assert await page.evaluate('window.hits') == 1
        try:
            await browser.manual_input(PreviewInput(action='click', frame_id=frame['id'], x=.28, y=.28))
        except ActionError as exc:
            assert exc.code == 'stale_frame'
        else:
            raise AssertionError('Consumed frame remained clickable')
        frame = await fresh(preview)
        await browser.manual_input(PreviewInput(action='drag', frame_id=frame['id'], x=.3, y=.4, end={'x':.6,'y':.7}))
        assert await page.evaluate('[window.down, window.up]') == [[270, 260], [540, 455]]
        await browser.resize(Viewport(width=760, height=560))
        reduced = await fresh(preview)
        assert (reduced['width'], reduced['height']) == (760, 560)
        await browser.set_control('agent', embedded=True)
        state = await browser.observe()
        assert state['viewport']['revision'] > snapshot['viewport']['revision']
        assert state['viewport']['width'] == 760 and state['viewport']['height'] == 560
        await asyncio.sleep(3.3)
        assert not preview.active
    finally:
        await preview.close()


async def main():
    async with async_playwright() as pw:
        context = await pw.chromium.launch_persistent_context(str(Path('.tmp/preview-verification-profile').resolve()),
            headless=True, executable_path=pw.chromium.executable_path, viewport={'width': 900, 'height': 650})
        try:
            page = context.pages[0]
            browser = AgentBrowser(page, set())
            try:
                await verify(browser, page)
            finally:
                await browser.close()
        finally:
            await context.close()
    print('Preview does not replace DOM IDs; handoff input works; stale frame, viewport and idle capture verified.')


if __name__ == '__main__':
    asyncio.run(main())
