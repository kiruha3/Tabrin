import re
from dataclasses import dataclass
from time import perf_counter

from . import sky_controls as ui
from . import sky_pointer
from .quick import elapsed
from .sky_metrics import mark
from .sky_results import ResultsTimeout, wait_for_results
from .sky_agent import Action, pause
from .sky_telegram import matches_name
from .win_ui import require, title


@dataclass(frozen=True)
class Choice:
    name: str
    item: ui.Item | None

    def identity(self):
        if self.item is None:
            return self.name, None
        return self.name, self.item.runtime, self.item.state, self.item.review, self.item.fingerprint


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


def is_submit(target):
    return isinstance(target, str) and re.search(r"\b(send|submit|post|publish)\b|отправ|опубликов", target, re.I)


def perform_target(task, window, vision, target, valid):
    if task.pointer != "gesture":
        return sky_pointer.point(window, vision, target, valid)
    from .sky_gesture import perform

    if not re.match(r"^(?:(?:double|right|left)[ -]?)?click\b|^(?:drag|scroll|press|hold|move)\b", target, re.I):
        target = "Click " + target
    return perform(window, vision, target, valid)


def document_context(window):
    documents = window.elements({"role": "document"}, 12)
    return (window.identity, title(window.hwnd), tuple(tuple(e.GetRuntimeId()) for e, _ in documents))


async def stream(task, window, report, worker, vision, valid, targets):
    source = ui.adapter(window)
    initial = None
    async for target in targets:
        structured = source.private or not isinstance(target, str) or is_submit(target)
        if structured:
            remaining = [target] + [item async for item in targets]
        require(valid(), "Задача остановлена")
        if initial is not None:
            current = await worker(document_context, window)
            require(initial == current, "Открытый документ изменился. Остаток плана отменён")
        if structured:
            await run(task, window, report, worker, vision, valid, remaining, None)
            break
        if initial is None:
            initial = await worker(document_context, window)
        mark("step")
        report["steps"].append(await worker(perform_target, task, window, vision, target, valid))
    if not report.get("review") and any(not step["verified"] for step in report["steps"]):
        report.update(scene="point", verified=False)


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
        mark("step")
        metrics = await worker(ui.execute, window, valid, source, action, item, vision, caption, True)
        verified = await worker(source.after, window, action, item, valid)
        if verified:
            mark("effect")
        report["steps"].append(dict(action=action.action, label=item.public, ms=elapsed(start),
                                    verified=verified, **metrics))
        if item.role == "option" and not verified:
            report.update(input_sent=True, verified=False, input_status="unknown")
            raise RuntimeError("Выбранный объект не подтверждён. Проверьте открытый объект")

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

        async def observe_options():
            entries = await observe()
            require(any(e.role == "textbox" and e.label == field.label and e.fingerprint in fingerprints
                        for e in entries), "Содержимое поиска изменилось")
            return await worker(options_for, source, window, entries)

        started = perf_counter()
        try:
            found = await wait_for_results(
                observe_options, valid=valid, context=context, expected_context=caption,
                ready=lambda options: chosen is not None or bool(options),
                timeout=6.0, interval=.12, min_samples=1 if chosen is not None else 2,
                stable_for=0 if chosen is not None else .3,
                key=lambda options: tuple(option.identity() for option in options),
            )
        except ResultsTimeout:
            report["lookup_timeout"] = True
            found = []
        report["lookup_ms"] = elapsed(started)
        if chosen is not None:
            matches = [option for option in found if option.identity() == chosen.identity()]
            require(len(matches) == 1, "Выбранный результат изменился. Повторите поиск")
            chosen = matches[0]
        elif len(found) == 1:
            chosen = found[0]
        else:
            report["choices"] = [dict(name=o.name, current=o.item is None) for o in found]
            question = "Найдено несколько вариантов. Выберите нужный" if found else "Поиск не дал устойчивого результата за 6 секунд. Уточните имя или название"
            pause(task, window, None, Action(action="ask", text=question), [], report, source,
                  caption, [], Remaining([step, *steps], found))
        if chosen.item is None:
            require(source.current_name(window) == chosen.name, "Открытый объект изменился")
            source.use_current = True
        else:
            source.verify_choice(window, chosen.item, [option.item for option in found if option.item])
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
        if is_submit(step):
            step = sky_pointer.InputStep(action="submit", target=step)
            require(not steps, "Отправка должна завершать план")
        if isinstance(step, str):
            require(not source.private, "Для личного чата укажите поиск, ввод или отправку")
            mark("step")
            report["steps"].append(await worker(perform_target, task, window, vision, step, valid))
        elif step.action == "select":
            await choose(step, None)
        elif step.action == "fill" and not source.private:
            mark("step")
            report["steps"].append(await worker(sky_pointer.fill, window, vision, step, valid))
        else:
            caption = context()
            role = "textbox" if step.action == "fill" else "button"
            options = [e for e in await observe() if e.review and e.role == role]
            if role == "button":
                options = [e for e in options if is_submit(e.label)]
            require(len(options) == 1, "Откройте нужное поле или проверьте черновик")
            action = Action(action="fill" if role == "textbox" else "click", id=1, text=step.text, target=step.target)
            pause(task, window, options[0], action, [], report, source, caption, [], Remaining(steps, []))
            if role == "button":
                report["review"]["draft"] = getattr(source, "draft", "")
            return
    if any(not entry["verified"] for entry in report["steps"]):
        report.update(scene="point", verified=False)
