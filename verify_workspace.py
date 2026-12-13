import os
from concurrent.futures import ThreadPoolExecutor

import httpx

base = os.environ.get('AGENT_BROWSER_TEST_URL', 'http://127.0.0.1:8093')
with httpx.Client(base_url=base, timeout=15) as client:
    def call(method, path, session=None, data=None):
        response = client.request(method, path, params={'session':session} if session else None, json=data)
        response.raise_for_status()
        return response.json()

    first = call('POST', '/api/sessions', data={'name':'Автор сценария'})['id']
    second = call('POST', '/api/sessions', data={'name':'Второй агент'})['id']
    try:
        title = 'QA-DEMO — Открытие формы'
        state = call('POST', '/api/cases/record', first, {'name':title})
        assert state['recording'].get('name') == title, state['recording']
        view = call('GET', '/api/workspace')
        author = next(b for b in view['sessions'] if b['id'] == first)
        assert author['recording']['name'] == title
        snapshot = state['snapshot']
        fields = {e['name']:e['id'] for e in snapshot['elements']}
        filled = call('POST', '/api/act', first, {'action':'fill', 'snapshot_id':snapshot['snapshot_id'],
                                                  'element':fields['Имя'],'value':'Тест списка'})
        snapshot = filled['snapshot']
        target = next(e for e in snapshot['elements'] if e['name']=='Открыть подтверждение')
        opened = call('POST','/api/act',first,{'action':'click','snapshot_id':snapshot['snapshot_id'],'element':target['id']})
        assert opened['ok'] and opened['snapshot']['dialog']
        save = call('POST','/api/cases/save', first, {'name':title})
        path = '/api/cases/' + save['id']
        view = call('GET', '/api/workspace')
        item = next(case for case in view['cases'] if case['id'] == save['id'])
        assert item['name'] == title and item['steps'] == 2 and item['author'] == 'Автор сценария'
        renamed = call('PATCH',path, data={'name':title + ' и подтверждения'})
        assert renamed['name'].endswith('и подтверждения')
        with ThreadPoolExecutor() as pool:
            jobs = [pool.submit(call,'POST',path+'/run',sid,{}) for sid in (first,second)]
            runs = [job.result() for job in jobs]
        assert all(run['ok'] for run in runs)
        assert {run['session_id'] for run in runs} == {first,second}
        report = call('GET','/api/workspace')
        entry = next(case for case in report['cases'] if case['id'] == save['id'])
        assert {r['session_id'] for r in entry['runs']} == {first,second}
        assert call('GET',path, second)['last_run']['session_id'] == second
        print('Named recordings, live catalog, author, rename, and results by session verified.')
    finally:
        for sid in (first,second):
            call('DELETE','/api/sessions/'+sid)
