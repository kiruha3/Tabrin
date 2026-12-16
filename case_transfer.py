import json
from typing import Literal
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from cases import TARGET_ACTIONS, TARGET_FIELDS, TARGET_STATE_FIELDS, sensitive_data, sensitive_step, sensitive_url
from files import FILE_ID, MAX_FILE_BYTES, file_path, file_reference, valid_name


TRANSFER_FORMAT = 'tabrin-cases'
STEP_FIELDS = {
    'navigate': ('url',), 'back': (), 'click': ('shift',), 'fill': ('value',), 'select': ('value',),
    'press': ('key',), 'scroll': ('pixels',), 'reveal': (), 'upload': ('file_id', 'file'),
}


def portable_url(value):
    parts = urlsplit(value)
    if parts.scheme not in {'http', 'https'} or not parts.hostname or sensitive_url(value):
        raise ValueError('Кейс содержит недопустимый или конфиденциальный адрес.')
    return parts


def validate_keys(value, keys):
    if value is not None and value.keys() - set(keys):
        raise ValueError('В кейсе есть неизвестные поля состояния.')


class TransferModel(BaseModel):
    model_config = ConfigDict(extra='forbid')


class FileReference(TransferModel):
    name: str = Field(max_length=180)
    bytes: int = Field(ge=0, le=MAX_FILE_BYTES)
    sha256: str = Field(pattern=r'^[0-9a-f]{64}$')

    @model_validator(mode='after')
    def check_name(self):
        if not valid_name(self.name):
            raise ValueError('Недопустимое имя тестового файла.')
        return self


class CaseState(TransferModel):
    url: str = Field(max_length=2048)
    dialog: str | None
    messages: list[str] = Field(max_length=30)
    focused: dict[str, str] | None = None
    target_state: dict[str, bool | str] | None = None

    @model_validator(mode='after')
    def check_state(self):
        portable_url(self.url)
        validate_keys(self.focused, TARGET_FIELDS)
        validate_keys(self.target_state, TARGET_STATE_FIELDS)
        return self


class CaseStep(TransferModel):
    action: Literal['navigate', 'back', 'click', 'fill', 'select', 'press', 'scroll', 'reveal', 'upload']
    before: CaseState
    after: CaseState
    target: dict[str, str] | None = None
    url: str | None = Field(default=None, max_length=2048)
    value: str | None = Field(default=None, max_length=8000)
    key: Literal['Enter', 'Escape', 'Tab', 'Shift+Tab', 'ArrowDown', 'ArrowUp', 'ArrowLeft', 'ArrowRight', 'Space'] | None = None
    pixels: int | None = Field(default=None, ge=-1500, le=1500)
    shift: bool | None = None
    file_id: str | None = Field(default=None, pattern=FILE_ID)
    file: FileReference | None = None

    @model_validator(mode='after')
    def check_step(self):
        allowed = set(STEP_FIELDS[self.action]) | {'action', 'before', 'after'}
        if self.action in TARGET_ACTIONS:
            allowed.add('target')
            if not self.target or not any(self.target.get(key) for key in ('name', 'test_id', 'node', 'row')):
                raise ValueError('В шаге отсутствует цель.')
        if self.model_fields_set - allowed:
            raise ValueError('В шаге есть поля другого действия.')
        validate_keys(self.target, TARGET_FIELDS)
        required = {'navigate': 'url', 'press': 'key', 'upload': 'file_id', 'fill': 'value', 'select': 'value'}
        if self.action in required and getattr(self, required[self.action]) is None:
            raise ValueError('В шаге отсутствует обязательное поле.')
        if self.url is not None:
            portable_url(self.url)
        if self.action == 'upload' and self.file is None:
            raise ValueError('В шаге отсутствует привязка тестового файла.')
        if sensitive_step(self.model_dump(exclude_unset=True)):
            raise ValueError('В шаге есть конфиденциальные данные.')
        return self


class PortableCase(TransferModel):
    id: str = Field(pattern=r'^[0-9a-f]{12}$')
    name: str = Field(min_length=1, max_length=100)
    start_url: str = Field(max_length=2048)
    steps: list[CaseStep] = Field(min_length=1, max_length=200)

    @model_validator(mode='after')
    def check_case(self):
        portable_url(self.start_url)
        if not self.name.strip() or sensitive_data(self.name):
            raise ValueError('Название кейса пустое или содержит конфиденциальные данные.')
        return self


class CaseSet(TransferModel):
    name: str = Field(min_length=1, max_length=100)
    case_ids: list[str] = Field(min_length=1, max_length=500)

    @model_validator(mode='after')
    def check_set(self):
        if not self.name.strip() or sensitive_data(self.name) or len(set(self.case_ids)) != len(self.case_ids):
            raise ValueError('Укажите название набора и неповторяющиеся кейсы.')
        return self


class CaseBundle(TransferModel):
    format: Literal['tabrin-cases']
    version: Literal[1]
    demo_url: str | None = Field(default=None, max_length=2048)
    cases: list[PortableCase] = Field(min_length=1, max_length=500)
    case_set: CaseSet | None = None

    @model_validator(mode='after')
    def check_bundle(self):
        if self.demo_url is not None:
            parts = portable_url(self.demo_url)
            if parts.scheme != 'http' or parts.hostname != '127.0.0.1' or parts.path != '/demo' or parts.query or parts.fragment:
                raise ValueError('Некорректный адрес демостраницы.')
        ids = {case.id for case in self.cases}
        if len(ids) != len(self.cases) or (self.case_set is not None and not set(self.case_set.case_ids) <= ids):
            raise ValueError('Нарушена привязка кейсов в наборе.')
        return self


def exported_case(case, uploads):
    projected = {key: case[key] for key in ('id', 'name', 'start_url')}
    steps = []
    for data in case['steps']:
        step = {key: value for key, value in data.items() if key in {'action', 'before', 'after', 'target', *STEP_FIELDS[data['action']]}}
        if step['action'] == 'upload' and 'file' not in step:
            path = file_path(uploads, step['file_id'])
            if path is None:
                raise ValueError('Для старого шага загрузки отсутствует тестовый файл.')
            step['file'] = file_reference(path)
        steps.append(step)
    return PortableCase.model_validate({**projected, 'steps': steps}).model_dump(exclude_unset=True)


def rebase_demo(case, source_url, dest_url):
    if not source_url or source_url == dest_url:
        return

    def replace_location(value):
        parts = urlsplit(value)
        if urlunsplit((parts.scheme, parts.netloc, parts.path, '', '')) == source_url:
            target = urlsplit(dest_url)
            return urlunsplit((target.scheme, target.netloc, target.path, parts.query, parts.fragment))
        return value

    case['start_url'] = replace_location(case['start_url'])
    for step in case['steps']:
        if 'url' in step:
            step['url'] = replace_location(step['url'])
        for key in ('before', 'after'):
            step[key]['url'] = replace_location(step[key]['url'])


def case_contents(case):
    return json.dumps([case['name'], case['start_url'], case['steps']], sort_keys=True, ensure_ascii=False)


def import_bundle(store, bundle, demo_url):
    combined = store.cases.copy()
    known = {case_contents(case): key for key, case in combined.items()}
    mapping = {}
    added, existing, conflicts = [], 0, 0
    for entry in bundle.cases:
        case = entry.model_dump(exclude_unset=True)
        rebase_demo(case, bundle.demo_url, demo_url)
        contents = case_contents(case)
        if contents in known:
            existing += 1
            mapping[entry.id] = known[contents]
            continue
        if case['id'] in combined or case['id'] in store.drafts:
            conflicts += 1
            while case['id'] in combined or case['id'] in store.drafts:
                case['id'] = uuid4().hex[:12]
        known[contents] = case['id']
        mapping[entry.id] = case['id']
        combined[case['id']] = {**case, 'author': 'Импорт'}
        added.append(case['id'])
    if added:
        store.write(combined)
    result = {'added': added, 'existing': existing, 'conflicts': conflicts}
    if bundle.case_set is not None:
        name = bundle.case_set.name
        keys = list(dict.fromkeys(mapping[key] for key in bundle.case_set.case_ids))
        item = next((item for item in store.sets.values() if item['name'] == name and item['case_ids'] == keys), None)
        result['set_id'] = (item or store.save_set(name, keys))['id']
    return result
