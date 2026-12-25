import asyncio
from dataclasses import dataclass
from time import perf_counter

from . import sky_controls as ui
from . import sky_pointer
from .quick import elapsed
from .sky_agent import Action, pause
from .sky_telegram import matches_name
from .win_ui import require, title


@dataclass(frozen=True)
class Choice:
    name: str
    item: ui.Item | None


@dataclass
class Remaining:
    steps: list
    options: list


def options_for(source, window, entries):
    options = [Choice(e.label, e) for e in entries if e.role == "option"]
    current = source.current_name(window)
    if current and any(matches_name(current, term) for term in source.terms):
        options.append(Choice(current, None))
    return options


def resolve(options, answer):
    if answer.startswith("#") and answer[1:].isdecimal():
        index = int(answer[1:]) - 1
        require(0 <= index < len(options), "Вариант недоступен")
        return options[index]
    matches = [option for option in options if matches_name(option.name, answer)]
    return matches[0] if len(matches) == 1 else None


async def run(task, window, report, worker, vision, valid, targets, resume):
    source = resume.source if resume else ui.adapter(window)
    steps = list(resume.continuation.steps if resume else targets)
    report["scene"] = "agent"

    def context():
        return source.context_key(title(window.hwnd))

    async def observe():
        return await worker(ui.observe, window, valid, source)

    async def execute(action, item, caption):
        start = perf_counter()
        metrics = await worker(ui.execute, window, valid, source, action, item, vision, caption, True)
        verified = await worker(source.after, window, action, item, valid)
        report["steps"].append(dict(action=action.action, label=item.public, ms=elapsed(start),
                                    verified=verified, **metrics))

    async def choose(step, previous):
        answer = previous.answers[-1]["answer"] if previous else ""
        chosen = resolve(previous.continuation.options, answer) if previous else None
        if chosen is None and answer:
            require(answer.isprintable(), "Проверьте текст поиска")
            step = step.model_copy(update=dict(text=answer, variants=[]))
        if step.text == "@current":
            require(source.current_name(window), "Не удалось определить открытый объект")
            source.use_current = True
            return
        source.terms = (step.text, *step.variants)
        fingerprints = {ui.fingerprint(t) for t in source.terms}
        caption = context()
        started = perf_counter()
        entries = await observe()
        fields = [e for e in entries if e.role == "textbox" and e.label.casefold() in ("поиск", "search")]
        require(len(fields) == 1, "Не удалось определить поле поиска")
        field = fields[0]
        if field.fingerprint not in fingerprints:
            require(chosen is None, "Поиск изменился. Выберите получателя заново")
            await execute(Action(action="fill", id=1, target=step.target, text=step.text), field, caption)
        else:
            report["steps"].append(dict(action="reuse", label=field.public, ms=elapsed(started), verified=True))
        last = None
        started = perf_counter()
        for _ in range(14):
            entries = await observe()
            require(context() == caption, "Выбранный объект изменился во время поиска")
            require(any(e.role == "textbox" and e.label == field.label and e.fingerprint in fingerprints
                        for e in entries), "Содержимое поиска изменилось")
            found = await worker(options_for, source, window, entries)
            if chosen is not None or (found and last == found and elapsed(started) >= 300):
                break
            last = found
            await asyncio.sleep(.09)
        else:
            found = []
        report["lookup_ms"] = elapsed(started)
        if chosen is not None:
            require(chosen in found, "Выбранный результат изменился. Повторите поиск")
        elif len(found) == 1:
            chosen = found[0]
        else:
            report["choices"] = [dict(name=o.name, current=o.item is None) for o in found]
            question = "Найдено несколько вариантов. Выберите нужный" if found else "Совпадений нет. Уточните имя или название"
            pause(task, window, None, Action(action="ask", text=question), [], report, source,
                  caption, [], Remaining([step, *steps], found))
        if chosen.item is None:
            require(source.current_name(window) == chosen.name, "Открытый объект изменился")
            source.use_current = True
        else:
            await execute(Action(action="click", id=1, target=step.target), chosen.item, caption)

    if resume:
        require(resume.caption == context(), "Окно изменилось. Проверьте текущий выбор")
        if resume.action.action == "ask":
            await choose(steps.pop(0), resume)
        else:
            await execute(resume.action, resume.item, resume.caption)
    while steps:
        require(valid(), "Задача остановлена")
        step = steps.pop(0)
        if isinstance(step, str):
            require(not source.private or not source.terms, "Для действия после выбора нужна точная команда")
            report["steps"].append(await worker(sky_pointer.point, window, vision, step, valid))
        elif step.action == "select":
            await choose(step, None)
        elif step.action == "fill" and not source.private:
            report["steps"].append(await worker(sky_pointer.fill, window, vision, step, valid))
        else:
            caption = context()
            role = "textbox" if step.action == "fill" else "button"
            options = [e for e in await observe() if e.review and e.role == role]
            require(len(options) == 1, "Откройте нужное поле или проверьте черновик")
            action = Action(action="fill" if role == "textbox" else "click", id=1, text=step.text, target=step.target)
            pause(task, window, options[0], action, [], report, source, caption, [], Remaining(steps, []))
            if role == "button":
                report["review"]["draft"] = getattr(source, "draft", "")
            return
    if any(not entry["verified"] for entry in report["steps"]):
        report.update(scene="point", verified=False)
