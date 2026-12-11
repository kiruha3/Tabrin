import json
from collections import Counter
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4


TARGET_FIELDS = ('role', 'name', 'region', 'row', 'kind', 'node', 'test_id')
TARGET_ACTIONS = {'click', 'fill', 'select', 'reveal'}
TARGET_STATE_FIELDS = ('checked', 'expanded', 'selected')
SENSITIVE_PARAMETERS = {'token', 'code', 'password', 'secret', 'access_token', 'refresh_token', 'id_token', 'api_key'}


def target_key(item):
    return {field: item[field] for field in TARGET_FIELDS if item.get(field)}


def state_key(target):
    return {field: value for field, value in target.items() if target.get('kind') != 'tree_toggle' or field != 'name'}


def target_state(item):
    return {field: item[field] for field in TARGET_STATE_FIELDS if field in item}


def sensitive_url(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        return True
    if parts.username or parts.password:
        return True
    return any(key.lower() in SENSITIVE_PARAMETERS for part in (parts.query, parts.fragment.rsplit('?', 1)[-1])
               for key, _ in parse_qsl(part, keep_blank_values=True))


def page_state(snapshot):
    if sensitive_url(snapshot['url']):
        return {'url': '[конфиденциальный URL]', 'dialog': None, 'messages': []}
    return {field: snapshot[field] for field in ('url', 'dialog', 'messages')}


def new_messages(before, after):
    return list((Counter(after['messages']) - Counter(before['messages'])).elements())


def case_urls(case):
    yield case['start_url']
    for step in case['steps']:
        if step.get('url'):
            yield step['url']
        yield step['before']['url']
        yield step['after']['url']


class CaseStore:
    def __init__(self, path):
        self.path = Path(path)
        self.cases = json.loads(self.path.read_text(encoding='utf-8')) if self.path.is_file() else {}

    def add(self, name, recording):
        case = {'id': uuid4().hex[:12], 'name': name, **recording}
        self.write({**self.cases, case['id']: case})
        return case

    def for_session(self, session_id):
        cases = []
        for case in self.cases.values():
            if any(sensitive_url(url) for url in case_urls(case)):
                cases.append({'id': case['id'], 'name': case['name'], 'steps': [],
                              'unavailable': 'Запишите кейс заново со страницы без конфиденциального URL.'})
                continue
            scoped = {key: value for key, value in case.items() if key != 'runs'}
            legacy = scoped.pop('last_run', None)
            own = case.get('runs', {}).get(session_id)
            if own:
                scoped['last_run'] = own
            elif legacy and session_id == 'main':
                scoped['last_run'] = legacy
            cases.append(scoped)
        return cases

    def remember(self, case_id, session_id, run):
        case = self.cases[case_id]
        runs = dict(case.get('runs', {}))
        runs.pop(session_id, None)
        runs[session_id] = run
        self.write({**self.cases, case_id: {**case, 'runs': dict(list(runs.items())[-24:])}})

    def write(self, cases):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix('.tmp')
        temporary.write_text(json.dumps(cases, ensure_ascii=False, indent=2), encoding='utf-8')
        temporary.replace(self.path)
        self.cases = cases
