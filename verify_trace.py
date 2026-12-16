import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

from app import BASE_URL, app


class TestBrowser:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.started = asyncio.Event()
        self.resume = asyncio.Event()
        self.snapshot_id = 1
        self.control_owner = 'agent'
        self.headed = True
        self.focuses = 0
        self.page = SimpleNamespace(url='https://example.test/', is_closed=lambda: False)
        self.sync_tabs = AsyncMock()

    async def set_control(self, owner):
        self.control_owner = owner
        self.snapshot_id += 1
        self.focuses += owner == 'human'

    async def act(self, _action):
        self.started.set()
        await self.resume.wait()
        self.snapshot_id += 1
        return {'ok': False, 'error': {'code': 'target_blocked', 'message': 'SECRET_MESSAGE'}}

    async def read_article(self, *_):
        return {'ok': True, 'text': 'SECRET_ARTICLE'}


async def verify():
    browser = TestBrowser()
    app.state.browser = browser
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL) as client:
        started = asyncio.create_task(client.post('/api/act', json={'action': 'fill', 'snapshot_id': 1,
                                                                   'element': 'e1', 'value': 'SECRET_VALUE'}))
        try:
            await asyncio.wait_for(browser.started.wait(), 1)
            response = await asyncio.wait_for(client.get('/api/trace'), 1)
            assert response.status_code == 200
            data = response.json()
            assert data['events'][-1]['status'] == 'running' and browser.snapshot_id == 1
            assert not started.done()
        finally:
            browser.resume.set()
            await started
        await client.get('/api/article?snapshot_id=2')
        events = (await client.get('/api/trace')).json()['events']
        assert [(e['operation'], e['status']) for e in events[-2:]] == [('fill', 'error'), ('article', 'ok')]
        assert events[-2]['error'] == 'target_blocked' and events[-2]['duration_ms'] >= 0
        assert 'SECRET_' not in json.dumps(events) and browser.snapshot_id == 2
        for _ in range(160):
            await client.get('/api/article?snapshot_id=2')
        data = (await client.get('/api/trace')).json()
        assert len(data['events']) == 120
        unchanged = await client.get('/api/trace', params={'revision': data['revision']})
        assert unchanged.status_code == 204
        handoff = await client.post('/api/control', json={'owner': 'human'})
        browser.sync_tabs.assert_awaited_once_with()
        assert handoff.json()['owner'] == 'human' and browser.focuses == 1
        held = await asyncio.wait_for(client.post('/api/act', json={'action': 'click', 'snapshot_id': 2, 'element': 'e1'}), 1)
        assert held.json()['error']['code'] == 'human_control' and browser.snapshot_id == 3
        blocked_read = await client.get('/api/article?snapshot_id=3')
        assert blocked_read.json()['error']['code'] == 'human_control'
        newer = (await client.get('/api/trace', params={'revision': data['revision']})).json()
        assert newer['control'] == {'owner': 'human', 'headed': True}
        await client.post('/api/control', json={'owner': 'agent'})
        assert browser.snapshot_id == 4
        browser.page.is_closed = lambda: True
        unavailable = await client.post('/api/control', json={'owner': 'human'})
        assert unavailable.status_code == 409 and unavailable.json()['error']['code'] == 'browser_closed'
    print('Trace reads are independent. Handoff blocks browser commands in manual mode and updates the journal.')


if __name__ == '__main__':
    asyncio.run(verify())
