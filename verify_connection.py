import os
from pathlib import Path

import httpx
from playwright.sync_api import expect, sync_playwright


base = os.environ.get('AGENT_BROWSER_TEST_URL', 'http://127.0.0.1:8091')
root = Path(__file__).resolve().parent

with httpx.Client(base_url=base, timeout=15) as client:
    created = client.post('/api/sessions', json={'name':'Проверка подключения'})
    created.raise_for_status()
    session = created.json()['id']
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, executable_path=pw.chromium.executable_path,
                                         args=['--disable-crash-reporter'])
            try:
                page = browser.new_page(viewport={'width':1400,'height':920})
                page.add_init_script("""Object.defineProperty(navigator, 'clipboard', {value:{
                    writeText(text) { window.copiedConnection = text; return Promise.resolve(); }
                }});""")
                page.goto(f'{base}/?session={session}')
                expect(page.get_by_role('heading', name='Tabrin', exact=True)).to_be_visible()
                copy = page.get_by_role('button', name='Скопировать подключение', exact=True)
                expect(copy).to_be_enabled(timeout=4000)
                copy.click()
                expect(page.get_by_text('Подключение скопировано.', exact=True)).to_be_visible()
                payload = page.evaluate('window.copiedConnection')
                assert payload.startswith('Tabrin — Проверка подключения')
                assert f'Сессия: {session}' in payload
                assert f'GET {base}/api/observe?session={session}' in payload
                assert f'POST {base}/api/act?session={session}' in payload
                assert f'POST {base}/api/cases/' in payload and 'snapshot_id' in payload
                assert not any(word in payload for word in ('tracker.slsoft.ru','cookie','password'))

                page.get_by_role('link', name='Основная', exact=True).click()
                expect(copy).to_be_enabled(timeout=4000)
                copy.click()
                payload = page.evaluate('window.copiedConnection')
                assert 'Сессия: main' in payload and session not in payload
                page.close()

                fallback = browser.new_page(viewport={'width':400,'height':850})
                fallback.add_init_script("""Object.defineProperty(navigator, 'clipboard', {value:{
                    writeText() { return Promise.reject(new Error('Clipboard unavailable')); }
                }});""")
                fallback.goto(f'{base}/?session={session}')
                fallback.get_by_role('button', name='Скопировать подключение', exact=True).click()
                panel = fallback.get_by_role('dialog', name='Подключение агента')
                expect(panel).to_be_visible()
                text = panel.get_by_role('textbox', name='Текст подключения')
                assert f'Сессия: {session}' in text.input_value()
                assert text.evaluate('(el) => el.scrollTop') == 0
                assert text.evaluate("(el) => el.readOnly && el.selectionEnd - el.selectionStart === el.value.length")
                assert fallback.evaluate('document.documentElement.scrollWidth <= innerWidth')
                fallback.set_viewport_size({'width':1180,'height':910})
                fallback.screenshot(path=str(root / 'output' / 'agent-connection-verified.png'))
                panel.get_by_role('button', name='Закрыть', exact=True).click()
                expect(panel).to_be_hidden()
            finally:
                browser.close()
    finally:
        client.delete(f'/api/sessions/{session}').raise_for_status()

print('Session-scoped copy, main tab switch, and manual fallback verified.')
