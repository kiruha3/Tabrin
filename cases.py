import json
import re
from collections import Counter
from pathlib import Path
from time import time
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4


TARGET_FIELDS = ('role', 'name', 'region', 'row', 'kind', 'node', 'test_id')
TARGET_ACTIONS = {'click', 'fill', 'select', 'reveal', 'upload'}
TARGET_STATE_FIELDS = ('checked', 'expanded', 'selected', 'sort')
SENSITIVE_PARAMETERS = {'token', 'code', 'password', 'secret', 'access_token', 'refresh_token', 'id_token', 'api_key',
                        'authorization', 'cookie', 'session_token', 'session_id', 'signature', 'sig', 'assertion'}
SENSITIVE_FIELD = re.compile(r'password|passphrase|парол[ья]|одноразов|код подтверждения|api.?key|access.?token|otp', re.I)
SECRET_TEXT = re.compile(r'\bBearer\s+\S+|\beyJ[\w-]{8,}\.[\w-]+\.[\w-]+|\bsk-[\w-]{16,}|'
                         r'\b(?:password|token|cookie|secret|api[_-]?key)\s*[:=]\s*[^\s,;]+', re.I)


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
    if parts.username is not None or parts.password is not None or SECRET_TEXT.search(url):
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


def sensitive_data(value):
    if isinstance(value, dict):
        return any(sensitive_data(item) for item in value.values())
    if isinstance(value, list):
        return any(sensitive_data(item) for item in value)
    return isinstance(value, str) and bool(SECRET_TEXT.search(value))


def sensitive_step(step):
    target = step.get('target') or {}
    return sensitive_data(step) or (step['action'] in {'fill', 'select'} and any(
        SENSITIVE_FIELD.search(target.get(field, '')) for field in ('name', 'test_id')
    ))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)


class CaseStore:
    def __init__(self, path):
        self.path = Path(path)
        self.cases = json.loads(self.path.read_text(encoding='utf-8')) if self.path.is_file() else {}
        self.drafts_path = self.path.with_name('drafts.json')
        self.history_root = self.path.parent / 'case-history'
        self.sets_path = self.path.with_name('case-sets.json')
        self.set_history_root = self.path.parent / 'set-history'
        saved = json.loads(self.drafts_path.read_text(encoding='utf-8')) if self.drafts_path.is_file() else {}
        self.drafts = {key: draft for key, draft in saved.items() if key not in self.cases}
        self.sets = json.loads(self.sets_path.read_text(encoding='utf-8')) if self.sets_path.is_file() else {}

    def add(self, name, recording, author):
        key = recording.get('id') or uuid4().hex[:12]
        case = self.cases.get(key)
        if case is None:
            case = {'id': key, 'name': name, 'author': author, 'start_url': recording['start_url'],
                    'steps': recording['steps']}
            self.write({**self.cases, key: case})
        self.remove_draft(key)
        return case

    def save_draft(self, recording):
        draft = {key: recording[key] for key in ('id', 'name', 'author', 'start_url', 'steps')}
        if recording.get('page_title') and not sensitive_data(recording['page_title']):
            draft['page_title'] = recording['page_title']
        draft['updated_at'] = int(time())
        if (sensitive_data(draft) or any(sensitive_url(url) for url in case_urls(draft)) or
                any(sensitive_step(step) for step in draft['steps'])):
            raise ValueError('В черновик нельзя записать конфиденциальное действие.')
        self.write_drafts({**self.drafts, draft['id']: draft})
        return draft

    def remove_draft(self, key):
        if key in self.drafts:
            self.write_drafts({item: draft for item, draft in self.drafts.items() if item != key})

    def write_drafts(self, drafts):
        write_json(self.drafts_path, drafts)
        self.drafts = drafts

    def rename(self, case_id, name):
        case = {**self.cases[case_id], 'name': name}
        self.write({**self.cases, case_id: case})
        return case

    def details(self, case_id, session_id):
        case = self.cases.get(case_id)
        if case is None:
            return None
        if any(sensitive_url(url) for url in case_urls(case)):
            return {'id': case_id, 'name': case['name'], 'steps': [],
                    'unavailable': 'Запишите кейс заново со страницы без конфиденциального URL.'}
        scoped = {key: value for key, value in case.items() if key != 'runs'}
        legacy = scoped.pop('last_run', None)
        own = case.get('runs', {}).get(session_id)
        if own:
            scoped['last_run'] = own
        elif legacy and session_id == 'main':
            scoped['last_run'] = legacy
        return scoped

    def for_session(self, session_id):
        return [self.details(case_id, session_id) for case_id in self.cases]

    def catalog(self):
        items = []
        fields = ('id', 'ok', 'at', 'verdict', 'session_id', 'session_name')
        for case in reversed(tuple(self.cases.values())):
            runs = case.get('runs', {}).values()
            items.append({'id': case['id'], 'name': case['name'], 'author': case.get('author'),
                          'steps': len(case['steps']), 'runs': [
                              {field: run[field] for field in fields if field in run} for run in runs
                          ]})
        return items

    def remember(self, case_id, session_id, run):
        write_json(self.history_root / case_id / (run['id'] + '.json'), run)
        case = self.cases[case_id]
        runs = dict(case.get('runs', {}))
        runs.pop(session_id, None)
        runs[session_id] = run
        self.write({**self.cases, case_id: {**case, 'runs': dict(list(runs.items())[-24:])}})

    def run_details(self, case_id, run_id):
        case = self.cases.get(case_id)
        if case is None or not re.fullmatch(r'[0-9a-f]{12}', run_id):
            return None
        path = self.history_root / case_id / (run_id + '.json')
        if path.is_file():
            return json.loads(path.read_text(encoding='utf-8'))
        runs = [*case.get('runs', {}).values(), case.get('last_run')]
        return next((run for run in runs if run and run['id'] == run_id), None)

    def history(self, case_id):
        case = self.cases.get(case_id)
        if case is None:
            return None
        saved = self.history_root / case_id
        runs = {run['id']: run for run in (*case.get('runs', {}).values(), case.get('last_run')) if run}
        for path in saved.glob('*.json'):
            run = json.loads(path.read_text(encoding='utf-8'))
            runs[run['id']] = run
        fields = ('id', 'ok', 'at', 'verdict', 'duration_ms', 'stand', 'role', 'revision', 'session_name')
        return [{field: run[field] for field in fields if field in run} for run in
                sorted(runs.values(), key=lambda run: run.get('started_ms', run['at'] * 1000), reverse=True)]

    def assess(self, case_id, run_id, actor, assessment):
        run = self.run_details(case_id, run_id)
        if run is None:
            return None
        assessments = {**run.get('assessments', {}), actor: assessment}
        run = {**run, 'assessments': assessments}
        write_json(self.history_root / case_id / (run_id + '.json'), run)
        return run

    def save_set(self, name, case_ids, set_id=None):
        item = {'id': set_id or uuid4().hex[:12], 'name': name, 'case_ids': case_ids}
        sets = {**self.sets, item['id']: item}
        write_json(self.sets_path, sets)
        self.sets = sets
        return item

    def remember_set_run(self, set_id, run):
        write_json(self.set_history_root / set_id / (run['id'] + '.json'), run)

    def set_runs(self, set_id):
        path = self.set_history_root / set_id
        runs = [json.loads(file.read_text(encoding='utf-8')) for file in path.glob('*.json')]
        return sorted(runs, key=lambda run: run['started_ms'], reverse=True)

    def set_run(self, set_id, run_id):
        if not re.fullmatch(r'[0-9a-f]{12}', run_id):
            return None
        path = self.set_history_root / set_id / (run_id + '.json')
        return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else None

    def write(self, cases):
        write_json(self.path, cases)
        self.cases = cases
