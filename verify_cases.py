import os
from concurrent.futures import ThreadPoolExecutor

import httpx


BASE = os.getenv('AGENT_BROWSER_TEST_URL', 'http://127.0.0.1:8091')


def req(client, path, body=None, session=None):
    if session:
        path += ('&' if '?' in path else '?') + 'session=' + session
    response = client.get(path) if body is None else client.post(path, json=body)
    response.raise_for_status()
    return response.json()


def target(snapshot, name):
    return next(e['id'] for e in snapshot['elements'] if e['name'] == name)


def act(client, session, snapshot, name, action='click', **extra):
    return req(client, '/api/act', {'action': action, 'snapshot_id': snapshot['snapshot_id'],
                                    'element': target(snapshot, name), **extra}, session)


with httpx.Client(base_url=BASE, timeout=30) as client:
    a = req(client, '/api/sessions', {'name': 'Проверка записи'})['id']
    b = req(client, '/api/sessions', {'name': 'Проверка прогона'})['id']
    try:
        with ThreadPoolExecutor() as pool:
            one, two = [job.result() for job in (pool.submit(req, client, '/api/observe', None, a),
                                                pool.submit(req, client, '/api/observe', None, b))]
        assert one['snapshot_id'] != two['snapshot_id']
        assert act(client, b, one, 'Открыть подтверждение')['error']['code'] == 'stale_snapshot'
        req(client, '/api/cases/record', {}, a)
        one = req(client, '/api/observe', session=a)
        one = act(client, a, one, 'Имя', 'fill', value='Проверка записи')['snapshot']
        result = act(client, a, one, 'Открыть подтверждение')
        assert result['ok'] and result['snapshot']['dialog']
        result = act(client, a, result['snapshot'], 'Сохранить заявку')
        assert result['ok'] and any('Проверка записи' in m for m in result['snapshot']['messages'])
        assert not req(client, '/api/observe', session=b)['messages']
        case = req(client, '/api/cases/save', {'name': 'Сохранение демо'}, a)
        assert len(case['steps']) == 3 and 'element' not in case['steps'][1]
        run = req(client, f"/api/cases/{case['id']}/run", {}, b)
        assert run['ok'] and len(run['steps']) == 3, run
        reopened = req(client, '/api/act', {'action': 'navigate', 'url': BASE + '/demo'}, b)
        assert any('Проверка записи' in m for m in reopened['snapshot']['messages'])
        listed = req(client, '/api/cases', session=b)
        assert any(item['id'] == case['id'] and item['last_run']['ok'] for item in listed['cases'])
        print('Recorded, saved and replayed three actions; scopes and storage verified.')
    finally:
        for session in (a, b):
            client.delete('/api/sessions/' + session).raise_for_status()
