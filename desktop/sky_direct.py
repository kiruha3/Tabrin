import re
from dataclasses import dataclass, replace
from time import perf_counter

from . import sky_controls as ui
from . import sky_pointer
from .quick import elapsed
from .sky_metrics import mark
from .sky_results import ResultsTimeout, wait_for_results
from .sky_agent import Action, pause
from .sky_telegram import latin, matches_name
from .win_ui import InputSent, require, title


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
    send_after_fill: bool = False
    unsent: bool = False
    approval: tuple | None = None


def is_send_step(step):
    return bool(is_submit(step)) if isinstance(step, str) else step.action == "submit"


def words(value):
    return re.findall(r"[a-z0-9]+", latin(value))


def matches_word(word, token):
    if word == token:
        return True
    if len(word) < 3:
        return False
    if word.endswith(("iy", "ii")):
        return token in {word[:-2] + suffix for suffix in ("e", "a", "yu", "omu")}
    if word.endswith(("a", "ya")):
        return token == word.removesuffix("a").removesuffix("y") + "e"
    return token in (word + "u", word + "e")


SEND_VERB = r"(?:напиши(?:те)?|отправь(?:те)?|пошли|скинь|ответь|перешли|send|message|text|reply)"
CHAT = r"(?:в\s+)?(?:(?:текущий|открытый|личный)\s+)*(?:чат|диалог|chat)\s+"


def addressed_to(prefix, name, chosen_by_user, bounded):
    prefix = prefix.strip().rstrip(":—–,").strip()
    if ":" in prefix:
        return False
    verb = re.search(rf"\b{SEND_VERB}\b", prefix)
    if not verb:
        return False
    before, after = prefix[:verb.start()].strip(), prefix[verb.end():].strip()
    if not after or after in ("сообщение", "текст"):
        chat = re.search(rf"\b{CHAT}", before)
        if not chat:
            return False
        address = before[chat.end():]
    else:
        address = re.sub(r"^(?:сообщение|текст)\s+", "", after)
        address = re.sub(rf"^(?:{CHAT}|в\s+|to\s+)", "", address)
        if bounded:
            address = re.sub(r"\s+(?:сообщение|текст)$", "", address)
    address = address.strip().strip("«»“”\"")
    if not address or re.search(r'[«»“”"]', address):
        return False
    if chosen_by_user and bounded:
        return True
    if address == name.casefold():
        return True
    if not all(re.fullmatch(r"[а-яёa-z0-9 ]+", value.casefold()) for value in (name, address)):
        return False
    parts, tokens = words(name), words(address)
    if not parts or len(parts) != len(tokens):
        return False
    return all(matches_word(part, token) for part, token in zip(parts, tokens))


def message_parts(goal, text):
    if not text:
        return None
    for opening, closing in (("«", "»"), ('"', '"'), ("“", "”")):
        before, quoted, after = goal.partition(opening + text + closing)
        if quoted:
            if after.strip() and (after.strip()[0] not in ".!?" or re.search(r'[«“"]', after)):
                break
            return before, after, True
    if goal.endswith(text) or (text[0].isupper() and goal.endswith(text[0].lower() + text[1:])):
        before = goal[:-len(text)]
        if before and before[-1] in " :—–," and not re.search(r'[«“"]', before):
            if ":" in before and (before.count(":") != 1 or not before.rstrip().endswith(":")):
                return None
            return before, "", before.rstrip().endswith(":")
    verb = re.search(rf"\b{SEND_VERB}\b\s+", goal, re.I)
    if verb:
        body = goal[verb.end():]
        candidates = [("«" + text + "»", True), ('"' + text + '"', True), ("“" + text + "”", True)]
        if not re.search(r'[«»“”"]', text):
            candidates.append((text, False))
            if text[0].isupper():
                candidates.append((text[0].lower() + text[1:], False))
        for candidate, bounded in candidates:
            if body.startswith(candidate) and body[len(candidate):len(candidate)+1].isspace():
                recipient = body[len(candidate):].strip()
                if not bounded and " " in candidate and not re.match(r"^(?:в|to)\s+", recipient, re.I):
                    return None
                if recipient and not re.search(r'[«»“”"]', recipient):
                    return goal[:verb.end()] + recipient, "", bounded
    return None


def explicit_message(goal, text, send, name, chosen_by_user):
    parts = message_parts(goal, text)
    if not parts:
        return False
    before, after, bounded = parts
    if not addressed_to(before.casefold(), name, chosen_by_user, bounded):
        return False
    if not send:
        return True
    command = re.sub(r"\bне спрашивай\b", "", (before + " " + after).casefold())
    return not re.search(r"\b(?:не|нельзя|черновик|без отправки|только|необходимо ли|draft|don't|do not)\b", command)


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
    return isinstance(target, str) and re.search(r"\b(send|submit|post|publish)\b|отправ(?!лени)|опубликов", target, re.I)


async def reveal_control(task, report, observe, execute, context, valid, entries, ready, purpose, caption):
    from .sky_navigation import choose as choose_transition

    visited = set()
    completed = []
    for _ in range(5):
        require(valid() and context() == caption, "Контекст изменился до поиска элемента")
        if ready(entries):
            return entries
        candidates = [e for e in entries if e.role in ("button", "tab", "menuitem", "link", "treeitem")
                      and not e.review and e.runtime not in visited and not is_submit(e.public)]
        if not candidates or report.get("navigation_steps", 0) >= 5:
            break
        blockers = [e for e in candidates if e.state == "dismiss_layer"]
        direct = [e for e in candidates if e.public.casefold() in purpose]
        if blockers:
            require(len(entries) == 1 and not completed, "Панель изменилась. Проверьте открытое окно")
            selected = blockers[0]
        elif len(direct) == 1:
            selected = direct[0]
        else:
            controls = [e.summary(i) for i, e in enumerate(candidates, 1)]
            index = await choose_transition(task, report, purpose[0], controls, completed, valid)
            if not index:
                break
            selected = candidates[index - 1]
        require(valid() and context() == caption, "Контекст изменился до нажатия")
        fresh = await observe()
        require(valid() and context() == caption, "Контекст изменился до нажатия")
        if ready(fresh):
            return fresh
        matches = [e for e in fresh if e.runtime == selected.runtime]
        require(len(matches) == 1 and matches[0] == replace(selected, rect=matches[0].rect),
                "Переход изменился до нажатия")
        if selected.state == "dismiss_layer":
            require(len(fresh) == 1 and selected == matches[0] and not selected.review,
                    "Панель изменилась. Проверьте открытое окно")
        selected = matches[0]
        entries = fresh
        visited.add(selected.runtime)
        completed.append(selected.public)
        report["navigation_steps"] = report.get("navigation_steps", 0) + 1
        description = f'the {selected.role} "{selected.public}"'
        if selected.state == "dismiss_layer":
            description = "the X button to close the open panel"
        if selected.public.casefold() in ("поиск", "search"):
            description = "the magnifying glass search button"
        action = Action(action="click", id=1, target=description)
        await execute(action, selected, caption)
        before = tuple((e.runtime, e.role, e.public, e.state) for e in entries)
        try:
            entries = await wait_for_results(
                observe, valid=valid, context=context, expected_context=caption,
                ready=lambda fresh: bool(fresh) and (
                    ready(fresh) or tuple((e.runtime, e.role, e.public, e.state) for e in fresh) != before),
                timeout=2, interval=.08, min_samples=2, stable_for=.12,
                key=lambda fresh: tuple((e.runtime, e.role, e.public, e.state) for e in fresh),
            )
        except ResultsTimeout:
            raise InputSent("После нажатия интерфейс не изменился. Повтора не было") from None
        if ready(entries):
            report["steps"][-1].update(verified=True, effect="appeared")
            mark("effect")
            return entries
        if not any(e.runtime == selected.runtime for e in entries):
            report["steps"][-1].update(verified=True, effect="gone")
            mark("effect")
    return entries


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


def expected_element(window, label, expected):
    require(document_context(window) == expected, "Открытый документ изменился")
    matches = window.elements({"name": label}, 2)
    require(document_context(window) == expected, "Открытый документ изменился")
    return tuple(tuple(element.GetRuntimeId()) for element, _ in matches)


async def checked_click(task, window, report, worker, vision, valid, step):
    require(not is_submit(step.target), "Для отправки нужна отдельная команда")
    require(step.appears.casefold() in task.goal.casefold(), "Ожидаемая надпись отсутствует в задаче")
    expected = await worker(document_context, window)

    async def observe():
        return await worker(expected_element, window, step.appears, expected)

    require(not await observe(), "Ожидаемый элемент уже виден до клика")
    mark("step")
    result = await worker(perform_target, task, window, vision, step.target, valid)
    report["steps"].append(result)
    started = perf_counter()
    try:
        await wait_for_results(observe, valid=valid, context=lambda: window.identity, expected_context=expected[0],
                               ready=lambda matches: len(matches) == 1, interval=.08, timeout=5)
    except ResultsTimeout:
        raise InputSent("Ожидаемый элемент не появился. Повторный клик не выполнялся") from None
    finally:
        result["effect_ms"] = elapsed(started)
    result.update(verified=True, effect="appeared")
    mark("effect")


async def stream(task, window, report, worker, vision, valid, targets):
    source = ui.adapter(window)
    initial = None
    async for target in targets:
        structured = (source.private or not isinstance(target, str) or is_submit(target)
                      or window.info["app"].lower() == "mspaint.exe")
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
    if not source.private and window.info["app"].lower() == "mspaint.exe":
        from .sky_drawing import verify_plan

        verify_plan(task.goal, steps)
    approved = None
    selected_context = None
    selected_name = ""
    chosen_by_user = False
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
        if item.review and source.private:
            require(context() == caption, "Получатель изменился. Повтор отключён")
        if verified:
            mark("effect")
        report["steps"].append(dict(action=action.action, label=item.public, ms=elapsed(start),
                                    verified=verified, **metrics))
        if verified and getattr(source, "effect", None) == "history" and action.action == "click":
            report["steps"][-1]["effect"] = "history"
        if item.role == "option" and not verified:
            report.update(input_sent=True, verified=False, input_status="unknown")
            raise RuntimeError("Выбранный объект не подтверждён. Проверьте открытый объект")

    async def choose(step, previous):
        nonlocal selected_context, selected_name, chosen_by_user
        answer = previous.answers[-1]["answer"] if previous else ""
        chosen = resolve(previous.continuation.options, answer) if previous else None
        if chosen is None and answer:
            require(answer.isprintable(), "Проверьте текст поиска")
            step = step.model_copy(update=dict(text=answer, variants=[]))
        if not previous and step.text == "@current":
            current = source.current_name(window)
            require(current, "Не удалось определить открытый объект")
            selected_context = context()
            selected_name = current
            require(source.current_name(window) == current, "Открытый объект изменился")
            source.use_current = True
            return
        source.terms = (step.text, *step.variants)
        fingerprints = {ui.fingerprint(t) for t in source.terms}
        caption = context()
        started = perf_counter()
        entries = await observe()
        def search_fields(items):
            return [e for e in items if e.role == "textbox" and e.label.casefold() in ("поиск", "search")]

        if not previous and not search_fields(entries):
            entries = await reveal_control(task, report, observe, execute, context, valid, entries,
                                           search_fields, ("поиск", "search"), caption)
        fields = search_fields(entries)
        require(len(fields) == 1, "Не удалось определить поле поиска")
        field = fields[0]
        if previous:
            require(source.search_identity == (field.runtime, field.fingerprint), "Поиск изменился. Выберите получателя заново")
        expected = field.fingerprint if field.fingerprint in fingerprints else ui.fingerprint(step.text)
        source.search_identity = (field.runtime, expected)
        if field.fingerprint not in fingerprints:
            require(chosen is None, "Поиск изменился. Выберите получателя заново")
            await execute(Action(action="fill", id=1, target=step.target, text=step.text), field, caption)
        else:
            report["steps"].append(dict(action="reuse", label=field.public, ms=elapsed(started), verified=True))

        async def observe_options():
            entries = await observe()
            require([(e.runtime, e.fingerprint) for e in search_fields(entries)] == [source.search_identity],
                    "Содержимое поиска изменилось")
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
        selected_context = context()
        selected_name = chosen.name
        chosen_by_user = bool(previous and answer.startswith("#"))
        current = source.current_name(window)
        if current:
            require(current.casefold() == selected_name.casefold(), "Открытый объект изменился")

    if resume:
        require(resume.caption == context(), "Окно изменилось. Проверьте текущий выбор")
        if resume.continuation.unsent:
            require(resume.answers[-1]["answer"] == "#1" and len(steps) == 1 and is_send_step(steps[0]),
                    "Продолжение отправки отменено")
            require(source.unsent_tail and source.unsent_tail == await worker(
                source.unsent_snapshot, window, resume.caption, valid), "История изменилась. Отправка отменена")
            selected_context = resume.caption
            approved = resume.continuation.approval
        elif resume.action.action == "ask":
            await choose(steps.pop(0), resume)
        else:
            await execute(resume.action, resume.item, resume.caption)
            if source.private:
                selected_context = resume.caption
            if resume.continuation.send_after_fill:
                approved = resume.caption, resume.action.text, resume.item.runtime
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
        elif isinstance(step, sky_pointer.DrawingStep):
            from .sky_drawing import document, draw, drawing_requested, select_pencil

            require(not steps and not resume and len(targets) == 1 and window.info["app"].lower() == "mspaint.exe"
                    and drawing_requested(task.goal) and not any(s.get("action") != "focus" for s in report["steps"]),
                    "Для рисунка выберите один холст Paint")
            original = await worker(document, window)
            mark("step")
            report["steps"].append(await worker(select_pencil, window, vision, valid))
            mark("step")
            report["steps"].append(await worker(draw, window, step, valid, original))
        elif isinstance(step, sky_pointer.CheckedClick):
            require(not source.private, "Для личного чата укажите поиск, ввод или отправку")
            await checked_click(task, window, report, worker, vision, valid, step)
        elif step.action == "select":
            await choose(step, None)
        elif step.action == "fill" and not source.private:
            entries = await observe()

            def editable(items):
                return [e for e in items if e.role == "textbox"]

            if entries and not editable(entries):
                entries = await reveal_control(task, report, observe, execute, context, valid, entries,
                                               editable, (step.target.casefold(),), context())
                if report.get("navigation_steps"):
                    require(editable(entries), "После перехода поле ввода не найдено")
            mark("step")
            report["steps"].append(await worker(sky_pointer.fill, window, vision, step, valid))
        else:
            caption = context()
            if selected_context is not None:
                require(caption == selected_context, "Получатель изменился")
            role = "textbox" if step.action == "fill" else "button"
            if role == "button" and approved is not None:
                require(approved == (caption, getattr(source, "draft", ""), getattr(source, "draft_editor", approved[2])),
                        "Получатель или черновик изменились")
            def candidates(entries):
                return [e for e in entries if e.review and e.role == role and (role != "button" or is_submit(e.label))]

            entries = await observe()
            if role == "button" and source.private and getattr(source, "draft", "") and not candidates(entries):
                snapshot = getattr(source, "unsent_snapshot", None)
                previous = await worker(snapshot, window, caption, valid) if snapshot and not steps else None
                try:
                    entries = await wait_for_results(
                        observe, valid=valid, context=context, expected_context=caption, ready=candidates,
                        timeout=3, interval=.08, min_samples=1,
                    )
                except ResultsTimeout:
                    if (previous and previous == await worker(snapshot, window, caption, valid)
                            and source.unsent_tail in (None, previous)):
                        require(valid() and context() == caption, "Окно изменилось. Продолжение отменено")
                        source.unsent_tail = previous
                        report.update(input_status="not_submitted", effect="draft", verified=False,
                                      choices=[dict(name="Продолжить отправку" if approved else "Проверить кнопку")])
                        question = "Кнопка недоступна, отправка не начиналась. Полный текст сохранён в поле."
                        pause(task, window, None, Action(action="ask", text=question), [], report, source,
                              caption, [], Remaining([step], [], unsent=True, approval=approved))
                    raise RuntimeError("Кнопка отправки недоступна. Текст введён, отправка не начиналась") from None
            options = candidates(entries)
            require(len(options) == 1, "Откройте нужное поле или проверьте черновик")
            action = Action(action="fill" if role == "textbox" else "click", id=1, text=step.text, target=step.target)
            send = (source.private and role == "textbox" and len(steps) == 1 and is_send_step(steps[0])
                    and task.confirmation != "panel")
            if role == "button" and approved is not None:
                editors = [e.runtime for e in entries if e.review and e.role == "textbox"]
                if not editors and getattr(source, "draft_editor", None):
                    editors = [source.draft_editor]
                require(source.private and not steps and editors == [approved[2]]
                        and approved[:2] == (caption, getattr(source, "draft", ""))
                        and context() == caption, "Получатель или черновик изменились")
                await execute(action, options[0], caption)
                approved = None
                continue
            if (task.confirmation == "auto" and source.private and role == "textbox"
                    and options[0].state == "empty" and (not steps or send)
                    and selected_context is not None and context() == selected_context
                    and explicit_message(task.goal, action.text, send, selected_name, chosen_by_user)):
                await execute(action, options[0], caption)
                if send:
                    approved = caption, action.text, options[0].runtime
                continue
            pause(task, window, options[0], action, [], report, source, caption, [], Remaining(steps, [], send))
            if send:
                report["review"]["send_after_fill"] = True
            if role == "button":
                report["review"]["draft"] = getattr(source, "draft", "")
            return
    if any(not entry["verified"] for entry in report["steps"]):
        report.update(scene="point", verified=False)
    elif report["steps"] and report["steps"][-1].get("effect"):
        report.update(verified=True, effect=report["steps"][-1]["effect"])
