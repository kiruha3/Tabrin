import base64
from datetime import datetime, timezone
from html import escape


VERDICTS = {'ok': 'OK', 'not_ok': 'Не OK', 'blocked': 'Заблокировано', 'review': 'Требует проверки'}
ACTIONS = {'navigate': 'Перейти', 'back': 'Назад', 'click': 'Нажать', 'fill': 'Ввести', 'select': 'Выбрать',
           'press': 'Клавиша', 'scroll': 'Прокрутить', 'reveal': 'Найти элемент', 'upload': 'Загрузить файл'}
REPORT_STYLE = ('@page{size:A4;margin:14mm}body{font:14px/1.45 Arial,sans-serif;color:#172b2c;'
                'max-width:950px;margin:18px auto;padding:0 12px}h1{margin:0}h2{font-size:17px;margin:0}p{margin:6px 0;'
                'overflow-wrap:anywhere}section{border-top:1px solid #dce7e1;padding:12px 0;break-inside:avoid}'
                '.status,figcaption{font-weight:bold}.frames{display:grid;grid-template-columns:1fr 1fr;gap:8px}'
                'figure{margin:0;padding:7px;border:1px solid #dce7e1;border-radius:6px}img{display:block;width:100%;height:auto}'
                '.set-case{margin-top:24px;padding-top:12px;border-top:2px solid #8eaaa0}')


def describe_state(state):
    if not state:
        return 'Нет данных'
    fields = [state.get('url'), state.get('dialog'), *state.get('messages', [])]
    if state.get('target_state'):
        fields.extend(f'{key}: {value}' for key, value in state['target_state'].items())
    return ' · '.join(field for field in fields if field) or 'Нет данных'


def run_report(case, run, evidence):
    expected_steps = run.get('case', case)['steps']
    date = datetime.fromtimestamp(run['at'], timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    cards = []
    for step in run['steps']:
        expected = expected_steps[step['index'] - 1] if step['index'] <= len(expected_steps) else {}
        target = (expected.get('target') or {}).get('name') or expected.get('key') or ''
        heading = ' · '.join(part for part in (f"Шаг {step['index']}", ACTIONS.get(expected.get('action')), target) if part)
        figures = []
        for side, label in (('before', 'До'), ('after', 'После')):
            path = evidence(run['id'], step.get('frames', {}).get(side, ''))
            image = base64.b64encode(path.read_bytes()).decode('ascii') if path is not None else None
            view = f'<img src="data:image/jpeg;base64,{image}" alt="{label}">' if image else '<p>Кадр отсутствует</p>'
            figures.append(f'<figure><figcaption>{label}</figcaption>{view}</figure>')
        verdict = VERDICTS.get(step.get('verdict'), 'Требует проверки')
        cards.append(f'<section><h2>{escape(heading)}</h2><p class="status">{escape(verdict)}</p>'
                     f'<div class="frames">{"".join(figures)}</div>'
                     f'<p><b>Ожидалось</b><br>{escape(describe_state(expected.get("after")))}</p>'
                     f'<p><b>Наблюдалось</b><br>{escape(describe_state(step.get("after")))}</p>'
                     f'<p>{escape(step.get("reason", ""))}</p></section>')
    evaluations = []
    for actor, heading in (('agent', 'Оценка агента'), ('human', 'Решение пользователя')):
        assessment = run.get('assessments', {}).get(actor)
        evaluation = 'Оценка отсутствует' if not assessment else ' · '.join((
            VERDICTS[assessment['verdict']], f"Шаг {assessment['step']}", assessment['reason']
        ))
        evaluations.append(f'<p><b>{heading}</b><br>{escape(evaluation)}</p>')
    title = escape(run.get('case', case)['name'])
    summary = ' · '.join(filter(None, (VERDICTS.get(run.get('verdict'), 'Требует проверки'), date,
                                       run.get('stand'), run.get('role'), f"{run.get('duration_ms', 0) / 1000:g} с",
                                       ('Редакция ' + run['revision']) if run.get('revision') else '')))
    artifacts = ''.join(f'<p>Файл шага {item["step"]}: {escape(item["name"])}</p>' for item in run.get('artifacts', []))
    return f'<header><h1>{title}</h1><p>{escape(summary)}</p>{"".join(evaluations)}{artifacts}</header>{"".join(cards)}'


def report_document(title, content):
    return ('<!doctype html><html lang="ru"><meta charset="utf-8">'
            f'<style>{REPORT_STYLE}</style><title>{escape(title)}</title>{content}</html>')


def report_html(case, run, evidence):
    return report_document(run.get('case', case)['name'], run_report(case, run, evidence))


def set_report_html(run, cases, evidence):
    date = datetime.fromtimestamp(run['at'], timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    totals = [f'{label}: {count}' for key, label in VERDICTS.items()
              if (count := sum(item['verdict'] == key for item in run['cases']))]
    content = [f'<header><h1>{escape(run["name"])}</h1><p>{date} · {run["duration_ms"] / 1000:g} с</p>'
               f'<p>{" · ".join(totals)}</p></header>']
    for index, (entry, recorded) in enumerate(cases, 1):
        delta = ''
        if entry['previous_verdict'] and entry['previous_verdict'] != entry['verdict']:
            delta = f'<p>Статус изменился: {VERDICTS[entry["previous_verdict"]]} → {VERDICTS[entry["verdict"]]}</p>'
        details = (run_report(recorded['case'], recorded, evidence) if recorded else
                   f'<p>{escape(entry.get("reason", "Кадры отсутствуют"))}</p>')
        content.append(f'<article class="set-case"><h2>{index}. {escape(entry["name"])}</h2>{delta}{details}</article>')
    return report_document(run['name'], ''.join(content))
