import asyncio
from pathlib import Path

from playwright.async_api import async_playwright

from app import Action, AgentBrowser


TRACKER = 'https://tracker.slsoft.ru/w/probe/kb/article'
FIXTURE = '''
<main class="knowledge-base-view">
  <div class="tree-node"><div class="node-item" role="button" aria-label="Sales" onclick="window.rowHits++">
    <div><div class="toggle-arrow" style="display:inline-block;width:35px;height:24px;cursor:pointer"
        onclick="event.stopPropagation(); this.firstElementChild.classList.toggle('rotate-90'); document.getElementById('folder').toggleAttribute('hidden')">
      <svg class="lucide-chevron-right" width="12" height="12"></svg></div><span>Sales</span>
      <span class="decorative">◆</span></div></div></div>
  <div id="folder" hidden><button>Презентации</button></div>
  <div class="tree-node"><div class="node-item" role="button" aria-label="Лист"><div><span>Лист</span></div></div></div>
  <div class="kb-article-container">
    <h1 class="app-detail-title">Материалы для продаж</h1>
    <div class="kb-article-content ProseMirror" contenteditable="true" role="textbox">
      <p>Публичный абзац.</p><h2>Заголовок</h2><p>Вторая строка.</p>
      <table><tr><td>Название</td><td>Статус</td></tr></table>
      <div hidden>Скрытая строка</div><div style="visibility:hidden">Скрытый стиль</div>
      <form><label>Чужая форма<input value="Личное значение"></label></form>
      <div contenteditable="true" role="textbox">Личный черновик</div>
      <div role="toolbar">Служебное меню</div><div class="sub-page-block" contenteditable="false">Подстатья</div>
    </div>
  </div>
  <div contenteditable="true" role="textbox">Другой редактор</div>
</main>
<script>window.rowHits = 0;</script>'''


def item(state, name):
    return next(entry for entry in state['elements'] if entry['name'] == name)


async def click(browser, state, target):
    return await browser.act(Action(action='click', snapshot_id=state['snapshot_id'], element=target['id']))


async def verify(browser, page):
    state = await browser.observe()
    arrow = item(state, 'Раскрыть Sales')
    assert arrow['expanded'] is False
    assert len([entry for entry in state['elements'] if entry.get('kind') == 'tree_toggle']) == 1
    opened = await click(browser, state, arrow)
    assert opened['ok'] and item(opened['snapshot'], 'Свернуть Sales')['expanded'] is True
    assert item(opened['snapshot'], 'Презентации') and await page.evaluate('rowHits') == 0
    assert (await click(browser, state, arrow))['error']['code'] == 'stale_snapshot'

    state = await browser.observe('Sales')
    arrow = item(state, 'Свернуть Sales')
    await page.locator('.node-item').first.evaluate("el => el.setAttribute('aria-label', 'Другой узел')")
    assert (await click(browser, state, arrow))['error']['code'] == 'target_changed'

    state = await browser.observe()
    arrow = item(state, 'Свернуть Другой узел')
    await page.locator('.toggle-arrow').evaluate('''el => {
      const {x,y,width,height} = el.getBoundingClientRect();
      const cover = document.createElement('div');
      cover.style.cssText = `position:fixed;left:${x}px;top:${y}px;width:${width}px;height:${height}px;z-index:100`;
      document.body.append(cover);
    }''')
    blocked = await click(browser, state, arrow)
    assert blocked['error']['code'] == 'blocked' and await page.evaluate('rowHits') == 0

    snapshot = blocked['snapshot']
    part = await browser.read_article(snapshot['snapshot_id'], 0, 24)
    assert part['ok'] and part['next_offset'] == 24 and part['title'] == 'Материалы для продаж'
    rest = await browser.read_article(snapshot['snapshot_id'], part['next_offset'], 2000)
    assert rest['ok'] and rest['next_offset'] is None
    text = part['text'] + rest['text']
    assert text == 'Публичный абзац.\n\nЗаголовок\n\nВторая строка.\n\nНазвание | Статус\n\nПодстатья', repr(text)
    assert 'text' not in snapshot
    await page.locator('.kb-article-content').evaluate('el => el.after(el.cloneNode(true))')
    assert (await browser.read_article(snapshot['snapshot_id'], 0, 2000))['error']['code'] == 'article_ambiguous'
    await page.goto('data:text/html,fixture')
    await page.set_content('<form><div contenteditable="true">Личный черновик</div></form>')
    assert (await browser.read_article(snapshot['snapshot_id'], 0, 2000))['error']['code'] == 'stale_snapshot'
    current = await browser.observe()
    assert (await browser.read_article(current['snapshot_id'], 0, 2000))['error']['code'] == 'article_unavailable'
    await page.set_content('''<article><form><h2>Чужой заголовок</h2></form>
      <h1>Обычная статья<span contenteditable="true">Личный заголовок</span></h1>
      <p>Текст без редактора.</p></article>''')
    current = await browser.observe()
    generic = await browser.read_article(current['snapshot_id'], 0, 2000)
    assert generic['ok'] and generic['title'] == 'Обычная статья' and 'Текст без редактора.' in generic['text']


async def verify_clicks(browser, page):
    await page.set_content('''<button id="target" onpointerenter="this.textContent='Other';
      this.onclick=()=>window.hit='other'" onclick="window.hit='original'">Original</button>''')
    state = await browser.observe()
    result = await click(browser, state, item(state, 'Original'))
    assert not result['ok'] and result['error']['code'] == 'target_changed'
    assert await page.evaluate('window.hit === undefined')

    await page.set_content('''<button onclick="window.resizedHit=true">Resize check</button>''')
    state = await browser.observe()
    await page.set_viewport_size({'width': 780, 'height': 560})
    result = await click(browser, state, item(state, 'Resize check'))
    assert not result['ok'] and result['error']['code'] == 'stale_snapshot'
    assert await page.evaluate('window.resizedHit === undefined')
    resized = result['snapshot']
    assert resized['viewport']['width'] == 780 and resized['viewport']['height'] == 560
    result = await click(browser, resized, item(resized, 'Resize check'))
    assert result['ok'] and await page.evaluate('window.resizedHit')


async def main():
    async with async_playwright() as playwright:
        context = await playwright.chromium.launch_persistent_context(
            str(Path('.tmp/article-verification-profile').resolve()), headless=True,
            executable_path=playwright.chromium.executable_path, viewport={'width': 1000, 'height': 820},
            args=['--disable-crash-reporter'],
        )
        try:
            await context.route(TRACKER, lambda request: request.fulfill(content_type='text/html; charset=utf-8', body=FIXTURE))
            page = context.pages[0]
            await page.goto(TRACKER)
            browser = AgentBrowser(page, set())
            try:
                await verify(browser, page)
                await verify_clicks(browser, page)
                print('Tree, article, viewport and target identity checks passed.')
            finally:
                await browser.close()
        finally:
            await context.close()


if __name__ == '__main__':
    asyncio.run(main())
