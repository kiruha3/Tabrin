import os
from time import sleep

import httpx


BASE = os.environ['AGENT_BROWSER_TEST_URL']
SITE = os.environ['AGENT_BROWSER_FIXTURE_URL']


with httpx.Client(base_url=BASE, timeout=20) as client:
    session = client.post('/api/sessions', json={'name': 'Проверка файлов'}).raise_for_status().json()['id']
    try:
        params = dict(session=session)
        register = client.post('/api/files/uploads', params=dict(params, name='fixture.txt'), content=b'tabrin-test')
        fixture = register.raise_for_status().json()
        assert client.post('/api/files/uploads', params=dict(params, name='../broken.txt'), content=b'x').status_code == 422
        result = client.post('/api/act', params=params, json={'action': 'navigate', 'url': SITE}).json()
        snapshot = result['snapshot']
        upload = next(item for item in snapshot['elements'] if item['name'] == 'Upload')
        body = {'action': 'upload', 'file_id': fixture['id'], 'element': upload['id'], 'snapshot_id': snapshot['snapshot_id']}
        result = client.post('/api/act', params=params, json=body).raise_for_status().json()
        assert result['ok'] and 'fixture.txt' in result['snapshot']['messages'], result
        snapshot = result['snapshot']
        link = next(item for item in snapshot['elements'] if item['name'] == 'Download')
        result = client.post('/api/act', params=params, json={'action': 'click', 'element': link['id'],
                             'snapshot_id': snapshot['snapshot_id']}).raise_for_status().json()
        assert result['ok'], result
        for attempt in range(10):
            downloads = client.get('/api/files', params=params).raise_for_status().json()['downloads']
            if downloads:
                break
            sleep(.15)
        file = downloads[0]
        assert client.get('/api/files/downloads/' + file['id'], params=params).raise_for_status().content == b'tabrin-test'
        assert client.get('/api/files/downloads/' + file['id']).status_code == 404
        client.post('/api/act', params=params, json={'action': 'navigate', 'url': SITE}).raise_for_status()
        snapshot = client.post('/api/cases/record', params=params, json={}).raise_for_status().json()['snapshot']
        for key in ('Tab', 'Tab', 'Tab', 'Enter'):
            result = client.post('/api/act', params=params,
                                 json={'action': 'press', 'key': key, 'snapshot_id': snapshot['snapshot_id']}).json()
            assert result['ok'], result
            snapshot = result['snapshot']
        assert 'Activated' in snapshot['messages'], snapshot
        case = client.post('/api/cases/save', params=params, json={'name': 'Keyboard fixture'}).raise_for_status().json()
        replay = client.post('/api/cases/' + case['id'] + '/run', params=params, json={}).raise_for_status().json()
        assert replay['ok'] and all(step['verified'] for step in replay['steps']), replay
        trace = client.get('/api/trace', params=params).raise_for_status().json()
        replay_event = next(event for event in reversed(trace['events']) if event['operation'] == 'replay')
        assert replay_event['status'] == 'ok' and 'error' not in replay_event, replay_event
    finally:
        client.delete('/api/sessions/' + session).raise_for_status()
print('File picker, downloaded bytes, session isolation and recorded keyboard replay verified.')
