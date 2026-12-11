import os
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

def serve_fixture():
    root = Path(__file__).resolve().parent
    runtime = root / '.tmp' / 'quality-runtime'
    fixture = root / '.tmp' / 'quality-fixture'
    for folder in (runtime, fixture):
        folder.mkdir(parents=True, exist_ok=True)
    for variable in ('TEMP', 'TMP', 'TMPDIR'):
        os.environ[variable] = str(runtime)
    os.environ.setdefault('AGENT_BROWSER_PORT', '8093')
    os.environ['AGENT_BROWSER_RUNTIME'] = str(runtime)
    os.environ.pop('AGENT_BROWSER_ORIGINS', None)
    for name in ('trace.html', 'console.html'):
        shutil.copyfile(root / name, fixture / name)
    shutil.copyfile(root / 'tests' / 'fixtures' / 'quality-demo.html', fixture / 'demo.html')
    import uvicorn
    import app
    app.ROOT = fixture
    uvicorn.run(app.app, host='127.0.0.1', port=app.PORT)


if sys.argv[1:] == ['--serve']:
    serve_fixture()
    raise SystemExit


base = os.environ.get('AGENT_BROWSER_TEST_URL', 'http://127.0.0.1:8093')
errors = []
with httpx.Client(base_url=base, timeout=20) as client:
    def call(method, path, session=None, **kwargs):
        if session:
            path += ('&' if '?' in path else '?') + 'session=' + session
        response = client.request(method, path, **kwargs)
        response.raise_for_status()
        return response.json()

    def post(path, session=None, body=None):
        return call('POST', path, session, json=body or {})

    def fresh(session):
        return call('GET', '/api/observe', session)

    def open_demo(session, fragment=''):
        assert post('/api/act', session, {'action':'navigate','url':base+'/demo'+fragment})['ok']

    def action(session, name, snapshot=None, operation='click', **extra):
        snapshot = snapshot or fresh(session)
        target = next(item['id'] for item in snapshot['elements'] if item['name'] == name)
        return post('/api/act', session, {'action':operation,'snapshot_id':snapshot['snapshot_id'],
                                          'element':target,**extra})

    def record(session, button, name):
        open_demo(session)
        post('/api/cases/record', session)
        assert action(session, button)['ok']
        return post('/api/cases/save', session, {'name':name})

    def check(name, passed):
        print(f'{name}: {"PASS" if passed else "FAIL"}', flush=True)
        if not passed:
            errors.append(name)

    ids = [post('/api/sessions', body={'name':f'Проверка {label}'})['id'] for label in ('A','B')]
    a, b = ids
    try:
        box = record(b, 'Показывать архив', 'Переключение флажка')
        assert action(a, 'Отключить изменение флажка')['ok']
        url = f"/api/cases/{box['id']}/run"
        with ThreadPoolExecutor() as pool:
            jobs = [pool.submit(post, url, session) for session in (a,b)]
            fail, good = [job.result() for job in jobs]
        check('No-op checkbox is rejected and parallel healthy checkbox passes', not fail['ok'] and good['ok'])
        check('Persisted run belongs to its session', all(
            next(case for case in call('GET','/api/cases',session)['cases'] if case['id']==box['id'])['last_run']['id']
            == run['id'] for session,run in ((a,fail),(b,good))))
        trace_a, trace_b = [call('GET','/api/trace',sid) for sid in (a,b)]
        events = [next(event for event in reversed(trace['events']) if event['operation']=='replay')
                  for trace in (trace_a,trace_b)]
        check('Replays overlap in time', max(e['at'] for e in events) < min(e['at']+e['duration_ms'] for e in events))
        artifact = client.get(fail['screenshot']) if fail.get('screenshot') else None
        check('Failure keeps before, after and screenshot', bool(
            not fail['ok'] and fail['steps'][0].get('before') and fail['steps'][0].get('after')
            and artifact is not None and artifact.content.startswith(b'\xff\xd8')))
        assert next(e for e in fresh(b)['elements'] if e['name']=='Показывать архив')['checked'] is True
        assert next(e for e in fresh(a)['elements'] if e['name']=='Показывать архив')['checked'] is False

        noop = record(a, 'Показывать архив', 'Команда без проверяемого эффекта')
        noop_run = post(f"/api/cases/{noop['id']}/run", a)
        check('No observed change is not presented as verified', noop_run['ok'] and
              noop_run['steps'][0].get('verified') is False)

        replacing = record(b, 'Пересоздать вкладку', 'Повторное создание цели')
        check('Recreated control state saved', replacing['steps'][0]['after'].get('target_state') == {'expanded':True})
        check('A no-op cannot satisfy a recreated control', not post(f"/api/cases/{replacing['id']}/run", a)['ok'])
        check('Recreated control state replayed', post(f"/api/cases/{replacing['id']}/run", b)['ok'])

        tree = record(b, 'Раскрыть Папка QA', 'Стрелка с меняющейся подписью')
        check('Tree toggle remains the same semantic target after renaming',
              tree['steps'][0]['after'].get('target_state') == {'expanded':True} and
              post(f"/api/cases/{tree['id']}/run", b)['ok'])

        status = record(b, 'Завершить проверку', 'Новое сообщение')
        assert action(a, 'Подставить старый итог')['ok']
        stale = post(f"/api/cases/{status['id']}/run", a)
        check('Existing status cannot satisfy a new status', not stale['ok'])
        assert action(a, 'Включить тестовый переход')['ok']
        private = post(f"/api/cases/{status['id']}/run", a)
        check('Redirect token is absent from failure and screenshot', not private['ok'] and
              'synthetic-redirect-token' not in str(private) and 'screenshot' not in private)
        assert action(a, 'Сбросить тестовые сбои')['ok']

        deferred = record(b, 'Показать раздел', 'Отложенный переход')
        check('Delayed control state saved', deferred['steps'][0]['after'].get('target_state') == {'expanded':True})
        check('Delayed control state replayed', post(f"/api/cases/{deferred['id']}/run", b)['ok'])

        repeated = record(b, 'Добавить такой же статус', 'Повторяющееся сообщение')
        check('Second occurrence is recorded as a new status',
              repeated['steps'][0]['after']['messages'] == ['Проверено'])
        assert action(a, 'Дублировать карточку 45')['ok']
        check('Single occurrence cannot satisfy an expected second one',
              not post(f"/api/cases/{repeated['id']}/run", a)['ok'])

        open_demo(b, '?grid')
        post('/api/cases/record', b)
        scoped = call('GET', '/api/observe?query=Карточка%2045', b)
        assert action(b, 'Открыть', scoped, operation='reveal')['ok']
        scoped = call('GET', '/api/observe?query=Карточка%2045', b)
        assert action(b, 'Открыть', scoped)['ok']
        grid = post('/api/cases/save', b, {'name':'Цель за пределами первых 40'})
        check('Card 45 resolves by its semantic scope', grid['steps'][1]['target']['region'] == 'Карточка 45' and
              post(f"/api/cases/{grid['id']}/run", b)['ok'])
        duplicate = post(f"/api/cases/{grid['id']}/run", a)
        check('Duplicate card rejects the action before click', not duplicate['ok'] and
              'неоднозначна' in duplicate['steps'][0]['reason'] and
              not any(m.startswith('Открыта карточка') for m in fresh(a)['messages']))


        open_demo(b)
        post('/api/cases/record', b)
        current = fresh(b)
        assert action(b, 'Показывать архив', current)['ok']
        assert action(b, 'Показывать архив', current)['error']['code'] == 'stale_snapshot'
        save = client.post('/api/cases/save', params={'session':b}, json={'name':'Неполная запись'})
        check('Failed action blocks save', save.status_code == 409)
        post('/api/cases/cancel', b)

        open_demo(b,'#/local?access_token=synthetic-fixture-token')
        start = client.post('/api/cases/record', params={'session':b}, json={})
        check('Token fragment is not recorded', start.status_code == 409)
        if start.is_success:
            post('/api/cases/cancel', b)
        open_demo(b)
        post('/api/cases/record',b)
        password = action(b,'Тестовый пароль',operation='fill', value='synthetic-password')
        check('Password stays out of responses and saved cases', password['ok'] and
            'synthetic-password' not in str(password) and call('GET','/api/cases/record',b)['recording']['error'])
        post('/api/cases/cancel', b)
    finally:
        for sid in ids:
            call('DELETE','/api/sessions/'+sid)
if errors:
    raise SystemExit('Failed regression checks: ' + '; '.join(errors))
