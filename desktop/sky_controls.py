from dataclasses import dataclass, replace
from hashlib import sha256
from time import perf_counter
import re

from comtypes import COMError

from .quick import Step
from .sky_date import date_fingerprint, date_state, set_date
from .sky_frame_access import checked_control, window_frames
from .sky_metrics import check_cursor, mark
from .win_ui import Control, Input, InputSent, Keyboard, NativeInput, automation, bounds, cursor, guard, require, title, uia, wait_for


@dataclass(frozen=True)
class Item:
    role: str
    label: str
    runtime: tuple
    rect: tuple
    public: str
    state: str
    review: bool
    fingerprint: bytes = b""
    date: bool = False

    def summary(self, number):
        return [number, "date" if self.date else self.role, self.public, self.state]

    def filled(self, text):
        digest = date_fingerprint(text) if self.date else self.fingerprint
        return replace(self, state="occupied", fingerprint=digest)


def middle(rect):
    left, top, right, bottom = rect
    return (left + right) // 2, (top + bottom) // 2


def value_of(element):
    pattern = element.GetCurrentPattern(uia.UIA_ValuePatternId)
    require(pattern, "Поле не поддерживает адресный ввод")
    return pattern.QueryInterface(uia.IUIAutomationValuePattern)


def fingerprint(value):
    return sha256(value.encode("utf-8")).digest()


def form_state(element, role):
    prop = element.GetCurrentPropertyValue
    if role == "combobox":
        if not prop(uia.UIA_IsExpandCollapsePatternAvailablePropertyId):
            return "", b""
        state = {0: "collapsed", 1: "expanded"}.get(prop(uia.UIA_ExpandCollapseExpandCollapseStatePropertyId), "")
        if state and prop(uia.UIA_IsValuePatternAvailablePropertyId):
            return state, fingerprint(value_of(element).CurrentValue)
    if role == "radio" and prop(uia.UIA_IsSelectionItemPatternAvailablePropertyId):
        return ("checked" if prop(uia.UIA_SelectionItemIsSelectedPropertyId) else "unchecked"), b""
    if role == "checkbox" and prop(uia.UIA_IsTogglePatternAvailablePropertyId):
        return {0: "unchecked", 1: "checked"}.get(prop(uia.UIA_ToggleToggleStatePropertyId), ""), b""
    return "", b""


def item(element, role, label, public=None, review=False, replaceable=None, *, remember_text=False):
    if not label or element.CurrentIsPassword or not element.CurrentIsEnabled or element.CurrentIsOffscreen:
        return None
    state, digest = "", b""
    if role == "textbox":
        try:
            value = value_of(element)
            if value.CurrentIsReadOnly:
                return None
            current = value.CurrentValue
            state = (replaceable or "occupied") if current else "empty"
            if (replaceable or remember_text) and current:
                digest = fingerprint(current)
        except (COMError, RuntimeError):
            return None
    elif role in ("combobox", "radio", "checkbox"):
        try:
            state, digest = form_state(element, role)
        except (COMError, RuntimeError):
            return None
    if role != "textbox" and re.search(
        r"отправ|удал|оплат|купить|опубликов|подписать|перевести|разрешить|оформить заказ|сохранить|"
        r"подтвердить|установить|запустить|разместить|пригласить|поделиться|"
        r"\b(send|delete|pay|buy|publish|submit|allow|transfer|purchase|save|confirm|install|run|share|invite)\b", label, re.I
    ):
        review = True
    return Item(role, label, tuple(element.GetRuntimeId()), bounds(element),
                public if public is not None else label, state, review, digest)


def adjacent_label(elements, index, documents):
    if index + 1 >= len(elements) or not documents:
        return ""
    control, _ = elements[index]
    label, info = elements[index + 1]
    if info["role"] != "text" or label.CurrentIsPassword or label.CurrentIsOffscreen:
        return ""
    left, top, right, bottom = bounds(control)
    x, y, end, base = bounds(label)
    if not (0 <= x - right <= bottom - top and y <= (top + bottom) // 2 < base):
        return ""
    if not any(l <= left < right <= end <= r and t <= min(top, y) < max(bottom, base) <= b
               for l, t, r, b in documents):
        return ""
    return info["name"].strip()


def file_field(element):
    try:
        if (element.CurrentFrameworkId != "Chrome" or element.CurrentIsPassword
                or not element.GetCurrentPropertyValue(uia.UIA_IsValuePatternAvailablePropertyId)
                or not element.GetCurrentPropertyValue(uia.UIA_IsInvokePatternAvailablePropertyId)):
            return None
        pattern = value_of(element)
        name, value = element.CurrentName, pattern.CurrentValue
        if not pattern.CurrentIsReadOnly or not value or not name.endswith(": " + value):
            return None
        label = name[:-len(value)-2].strip()
        if not label or len(label) > 80 or "\n" in label:
            return None
        state = "empty" if value.casefold() in ("не выбран ни один файл", "no file chosen", "no file selected") else "occupied"
        entry = item(element, "file", label)
        return replace(entry, state=state, fingerprint=fingerprint(value)) if entry else None
    except (AttributeError, COMError, RuntimeError):
        return None


def standard(window, *, remember_text=False):
    roles = {"button", "textbox", "checkbox", "combobox", "link", "option", "tab", "menuitem", "radio", "treeitem"}
    elements = window.elements({}, 200)
    documents = [bounds(e) for e, d in elements if d["role"] == "document"]
    for index, (element, info) in enumerate(elements):
        name, role = info["name"].strip(), info["role"]
        if not info["enabled"] or role not in roles:
            continue
        if not name and role in ("radio", "checkbox"):
            name = adjacent_label(elements, index, documents)
        x, y = middle(bounds(element))
        if documents and not any(l <= x < r and t <= y < b for l, t, r, b in documents):
            continue
        if role == "button" and ": " in name:
            try:
                if element.CurrentFrameworkId == "Chrome":
                    properties = element.CurrentAriaProperties
                    if not isinstance(properties, str):
                        continue
                    if (re.search(r"(?:^|;)\s*readonly\s*=\s*true\s*(?:;|$)", properties, re.I)
                            or element.GetCurrentPropertyValue(uia.UIA_IsValuePatternAvailablePropertyId)):
                        field = file_field(element)
                        if field and documents:
                            yield element, field
                        continue
                    full_name = element.CurrentName
                    if not isinstance(full_name, str) or full_name[:180].strip() != name:
                        continue
                    prefix = full_name.partition(": ")[0].strip()
                    if prefix and len(prefix) <= 80 and "\n" not in full_name:
                        button = item(element, role, full_name)
                        if button:
                            yield element, replace(button, label=prefix, public=prefix, fingerprint=fingerprint(full_name))
                    continue
            except (AttributeError, COMError, RuntimeError):
                continue
        if not 0 < len(name) <= 80 or "\n" in name:
            continue
        entry = item(element, role, name, remember_text=remember_text)
        if entry and role == "textbox":
            state = date_state(element)
            if state is not None:
                entry = replace(entry, date=True, state=state[0], fingerprint=state[1])
        yield element, entry


class Accessible:
    use_current = False
    terms = ()
    search_identity = None
    private = False
    field_documents = None
    expected_fields = ()
    file_target = None
    attachment = None

    def remember_field(self, action, selected):
        if action.action == "attach":
            expected = replace(selected, state="occupied", fingerprint=fingerprint(action.text))
        elif action.action == "select":
            expected = replace(selected, fingerprint=fingerprint(action.text))
        elif action.action == "fill" and selected and (selected.date or self.file_target):
            expected = selected.filled(action.text)
            if not selected.date:
                expected = replace(expected, fingerprint=fingerprint(action.text))
        elif action.action == "click" and selected and selected.state in ("checked", "unchecked"):
            expected = replace(selected, state="checked" if selected.state == "unchecked" else "unchecked")
        else:
            return
        self.expected_fields += (expected,)

    def verify_fields(self, entries):
        for expected in self.expected_fields:
            matches = [e for e in entries if e.runtime == expected.runtime]
            require(len(matches) == 1, "Не удалось подтвердить выбранное поле")
            current = matches[0]
            if expected.role == "combobox" and current.state in ("collapsed", "expanded"):
                expected = replace(expected, state=current.state)
            require(current == replace(expected, rect=current.rect),
                    "Значение поля изменилось после выбора. Повторный ввод не выполнялся")

    def documents(self, window):
        return tuple(sorted(tuple(e.GetRuntimeId()) for e, _ in window.elements({"role": "document"}, 200)))

    def check_documents(self, window):
        if self.field_documents is not None:
            require(self.documents(window) == self.field_documents, "Документ изменился. Выберите поле заново")
            if self.file_target:
                from .sky_attachment import target_key

                require(target_key(window, self.field_documents) == self.file_target, "Выбранная форма изменилась")

    def current_name(self, window):
        return ""

    def verify_choice(self, window, item, options):
        pass

    def context_key(self, caption):
        return caption

    def review_target(self, window, caption):
        return caption

    def items(self, window):
        return standard(window, remember_text=True) if self.file_target else standard(window)

    def before_submit(self, window):
        pass

    def check_before_submit(self, window):
        pass

    def check_submission_state(self, window, button):
        pass

    def after(self, window, action, selected, valid):
        if action.action == "attach":
            expected = replace(selected, state="occupied", fingerprint=fingerprint(action.text))

            def attached():
                entries = observe(window, valid, self)
                self.check_documents(window)
                self.verify_fields(entries)
                matches = [e for e in entries if e.runtime == selected.runtime]
                return len(matches) == 1 and matches[0] == replace(expected, rect=matches[0].rect)

            try:
                wait_for(attached, "Вложение не подтверждено", 2)
                self.attachment.check()
                require(valid(), "Управление остановлено")
            except Exception:
                raise InputSent("Не удалось подтвердить вложение в форме. Повтор отключён") from None
            return True
        if action.action == "click" and selected and selected.state in ("checked", "unchecked", "expanded", "collapsed"):
            expected = {"checked": "unchecked", "unchecked": "checked", "expanded": "collapsed", "collapsed": "expanded"}
            def updated():
                require(valid(), "Управление остановлено")
                self.check_documents(window)
                entries = [e for e in observe(window, valid, self)
                           if e.runtime == selected.runtime and e.role == selected.role and e.label == selected.label
                           and e.public == selected.public and e.review == selected.review]
                return len(entries) == 1 and entries[0].state == expected[selected.state]

            try:
                wait_for(updated, "Состояние элемента не подтверждено", 1.2)
            except (COMError, RuntimeError):
                raise InputSent("Состояние элемента не подтверждено. Повторный клик не выполнялся") from None
            return True
        return action.action in ("fill", "select")


class PrivateWebView(Accessible):
    private = True

    def __init__(self):
        self.selection = ""

    def review_target(self, window, caption):
        return self.selection or caption

    def items(self, window):
        from .sky_telegram import latin

        entries = window.elements({}, 200)
        search = [e for e, d in entries if d["role"] == "textbox" and d["name"].casefold() in ("поиск", "search")]
        query = latin(value_of(search[0]).CurrentValue) if len(search) == 1 else ""
        matches = []
        for element, info in entries:
            role, name = info["role"], info["name"].strip()
            if role == "textbox" and name.casefold() in ("поиск", "search"):
                yield element, item(element, role, name, replaceable="search")
            elif role in ("tab", "button") and re.fullmatch(
                "чаты|звонки|контакты|календарь|встречи|файлы|поиск|назад|chats|calls|contacts|calendar|files|search|back", name, re.I
            ):
                yield element, item(element, role, name)
            elif query and role in ("option", "button"):
                match = re.match(r"^(?:[A-ZА-ЯЁ]{1,3} )?([\w-]+),\s*([\w-]+)\b", name)
                if match and any(all(any(word.startswith(part) for word in latin(" ".join(match.groups())).split())
                                     for part in latin(term).split()) for term in (self.terms or [query]) if term.strip()):
                    matches.append((", ".join(match.groups()), element))
        if query:
            require(self.terms or len(matches) <= 1, "Несколько контактов. Уточните поиск")
            for name, element in matches:
                yield element, item(element, "option", name, public="Личное совпадение с поиском")
        elif self.selection and self.active(window):
            for editor, _ in window.elements({"role": "textbox"}, 30):
                if "ProseMirror" in (editor.CurrentClassName or ""):
                    yield editor, item(editor, "textbox", "Сообщение", review=True)

    def active(self, window):
        expected = set(re.findall(r"[\w-]+", self.selection.casefold()))
        return any(expected <= set(re.findall(r"[\w-]+", info["name"].casefold()))
                   for _, info in window.elements({"role": "document"}, 12))

    def after(self, window, action, selected, valid):
        if selected and selected.role == "option":
            self.selection = selected.label
            wait_for(lambda: valid() and self.active(window), "Нужно проверить открывшийся диалог", 1.8)
            return True
        return super().after(window, action, selected, valid)


def adapter(window):
    if window.info["app"].lower() == "dion.exe":
        return PrivateWebView()
    if window.info["app"].lower() == "telegram.exe":
        from .sky_telegram import Telegram

        return Telegram()
    return Accessible()


def controls(window, valid, source):
    guard()
    require(valid(), "Управление остановлено")
    window.verify()
    require("tabrin" not in title(window.hwnd).casefold(), "Управление панелью Tabrin недоступно")
    pairs = source.items(window)
    box = window.client_box()
    found = []
    for element, entry in pairs:
        if entry is None:
            continue
        x, y = middle(entry.rect)
        if box[0] <= x < box[2] and box[1] <= y < box[3]:
            found.append((element, entry))
        if len(found) == 60:
            break
    return found


def observe(window, valid, source):
    return [entry for _, entry in controls(window, valid, source)]


def aim(window, valid, vision, action, selected, direct=False):
    point, metrics, _ = aim_with_access(window, valid, vision, action, selected, direct)
    return point, metrics


def aim_with_access(window, valid, vision, action, selected, direct):
    from .vision import TargetChanged, verify_scene

    mouse = cursor()
    check_cursor(mouse)
    target = action.target or f'the {selected.role} "{selected.label}"'
    if selected.public != selected.label:
        target = f'the search result "{selected.label}"'
    left, top, right, bottom = selected.rect
    cropped = direct and not selected.review and selected.role in ("textbox", "option", "button")
    margins = ((90, 80, 190), (24, 26, 26)) if cropped else ((0, 0, 0),)
    metrics = dict(source="dexter", prediction_ms=0)
    box = access = None
    for attempt, (horizontal, above, below) in enumerate(margins):
        if attempt:
            require(valid() and (access is None or access.available()), "Управление остановлено")
            require(cursor() == mouse, "Курсор был перемещён. Нажатие отменено")
            metrics["reaimed"] = True
        captured_at = perf_counter()
        current_box, image = window.capture()
        require(box is None or current_box == box, "Окно переместилось. Нажатие отменено")
        box = current_box
        offset_x = offset_y = 0
        frame = image
        if cropped:
            offset_x = max(0, left - box[0] - horizontal)
            offset_y = max(0, top - box[1] - above)
            frame = image.crop((offset_x, offset_y, min(image.width, right - box[0] + horizontal),
                                min(image.height, bottom - box[1] + below)))
        mark("capture")
        area = (offset_x, offset_y, *frame.size) if cropped else None
        with window_frames(window, box, valid, captured_at, area) as access:
            require(valid(), "Управление остановлено")
            px, py = vision.predict(frame, Step(action="locate", target=target[:200], timeout_ms=8000), valid)
            require(access is None or access.available(), "Изменились условия захвата окна")
        point = px + offset_x, py + offset_y
        x, y = box[0] + point[0], box[1] + point[1]
        metrics["prediction_ms"] += vision.dexter.timing["prediction_ms"]
        if left <= x < right and top <= y < bottom:
            break
    if not (left <= x < right and top <= y < bottom):
        require(not direct, "Dexter не попал в выбранный элемент за две попытки. Ввод отменён"
                if cropped else "Dexter не попал в выбранный элемент. Ввод отменён")
        metrics["source"] = "uia_fallback"
        x, y = middle(selected.rect)
        point = x-box[0], y-box[1]
    try:
        verify_scene(window, box, image, point, mouse)
    except TargetChanged as error:
        error.prediction_ms = metrics["prediction_ms"]
        require(cursor() == mouse, "Курсор был перемещён. Нажатие отменено")
        require(access is None or access.available(), "Изменились условия захвата окна")
        raise
    require(access is None or access.available(), "Изменились условия захвата окна")
    return (x, y), metrics, access


def type_text(native, element, text):
    focused = automation.GetFocusedElement()
    require(focused and tuple(focused.GetRuntimeId()) == tuple(element.GetRuntimeId())
            and not focused.CurrentIsPassword and not value_of(focused).CurrentValue,
            "Фокус или содержимое поля изменились")
    payload = text.encode("utf-16-le")
    events = []
    for i in range(0, len(payload), 2):
        unit = int.from_bytes(payload[i:i+2], "little")
        events.extend(Input(kind=1, keyboard=Keyboard(0, unit, flag)) for flag in (4, 6))
    native._send(events)


def execute(window, valid, source, action, selected, vision=None, expected_context=None, direct=False):
    access = None

    def verify_context():
        window.verify()
        if getattr(source, "field_documents", None) is not None:
            source.check_documents(window)
        require(valid() and (access is None or access.available()), "Управление остановлено")
        require(expected_context is None or source.context_key(title(window.hwnd)) == expected_context,
                "Заголовок окна изменился. Действие отменено")

    def verify_submit():
        source.check_before_submit(window)
        require(any(entry == selected for _, entry in controls(window, valid, source)), "Черновик или кнопка изменились")
        source.check_submission_state(window, element)
        require(tuple(element.GetRuntimeId()) == selected.runtime, "Кнопка отправки изменилась")
        verify_context()

    if action.action == "attach":
        from .sky_attachment import document_key
        from .sky_file_dialog import choose_file

        attachment = source.attachment
        require(type(source) is Accessible and source.file_target and source.field_documents
                and attachment and attachment.path.name == action.text and selected.role == "file"
                and not selected.review and selected.fingerprint != fingerprint(action.text),
                "Нельзя подтвердить замену вложения")
        mouse = cursor()

        def verify_file():
            attachment.check()
            fields = [e for e, _ in window._read_elements({"role": "button"}, 200)
                      if tuple(e.GetRuntimeId()) == selected.runtime]
            require(len(fields) == 1 and file_field(fields[0]) == selected, "Поле вложения изменилось")
            require(document_key(window) == source.file_target, "Выбранная форма изменилась")
            require(valid() and mouse == cursor(), "Управление остановлено или курсор перемещён")

        def open_picker():
            pairs = controls(window, valid, source)
            source.verify_fields([entry for _, entry in pairs])
            matches = [control for control, entry in pairs if entry == selected]
            require(len(matches) == 1, "Поле вложения изменилось")
            field = matches[0]
            invoke = field.GetCurrentPattern(uia.UIA_InvokePatternId).QueryInterface(uia.IUIAutomationInvokePattern)
            control = Control.from_element(window.hwnd, field)
            verify_context()
            control.verify(*middle(selected.rect))
            require(file_field(field) == selected, "Поле вложения изменилось")
            window.verify()
            require(cursor() == mouse and valid(), "Управление остановлено или курсор перемещён")
            mark("input_started")
            invoke.Invoke()
            mark("input")

        verify_context()
        choose_file(window, valid, open_picker, attachment.path, verify_file)
        return dict(source="uia_file")
    require(not selected or selected.role != "file", "Для поля файла нужен выбор вложения")
    if action.action == "select":
        from .sky_select import select_option

        source.check_documents(window)
        return select_option(window, valid, source, selected, action.text, expected_context)
    if action.action == "fill" and selected and selected.date:
        source.check_documents(window)
        return set_date(window, valid, source, selected, action.text, expected_context)
    if action.action == "scroll":
        result = window.execute([Step(action="scroll", pixels=action.pixels)], valid)
        require(result["ok"], result.get("error", "Прокрутка недоступна"))
        return
    editor = source.private and selected.review and selected.role == "textbox" and action.action == "fill"
    submit = source.private and selected.review and selected.role == "button" and action.action == "click"
    if editor or submit:
        verify_context()
        matches = [(element, entry) for element, entry in controls(window, valid, source)
                   if entry.review and entry.role == selected.role and entry.runtime == selected.runtime
                   and entry.label == selected.label and entry.state == selected.state
                   and entry.fingerprint == selected.fingerprint]
        require(len(matches) == 1, "Получатель, поле или черновик изменились")
        element, selected = matches[0]
        if submit:
            source.before_submit(window)
        if submit and element.GetCurrentPropertyValue(uia.UIA_IsInvokePatternAvailablePropertyId):
            invoke = element.GetCurrentPattern(uia.UIA_InvokePatternId).QueryInterface(uia.IUIAutomationInvokePattern)
            verify_context()
            require(element.CurrentIsEnabled and not element.CurrentIsOffscreen and not element.CurrentIsPassword
                    and tuple(element.GetRuntimeId()) == selected.runtime, "Кнопка отправки изменилась")
            with NativeInput():
                verify_context()
                verify_submit()
                mark("input_started")
                try:
                    invoke.Invoke()
                except COMError as error:
                    raise InputSent("Не удалось проверить отправку. Не повторяйте действие") from error
                mark("input")
            return dict(source="uia_invoke")
        if editor:
            vision = None
    if vision:
        from .vision import TargetChanged

        try:
            (x, y), metrics, access = aim_with_access(window, valid, vision, action, selected, direct)
        except TargetChanged as previous:
            if (source.private or selected.review or selected.role != "button" or action.action != "click"
                    or expected_context is None):
                raise
            verify_context()
            matches = [entry for entry in observe(window, valid, source)
                       if entry.runtime == selected.runtime]
            require(len(matches) == 1 and matches[0].rect != selected.rect
                    and matches[0] == replace(selected, rect=matches[0].rect),
                    "Не удалось подтвердить перемещение той же кнопки")
            selected = matches[0]
            verify_context()
            (x, y), metrics, access = aim_with_access(window, valid, vision, action, selected, direct)
            metrics["prediction_ms"] = metrics.get("prediction_ms", 0) + previous.prediction_ms
            metrics["reaimed"] = True
    else:
        (x, y), metrics = middle(selected.rect), dict(source="uia")
    with NativeInput() as native:
        current = controls(window, valid, source)
        if type(source) is Accessible and source.file_target:
            source.verify_fields([entry for _, entry in current])
        matches = [e for e, entry in current if entry == selected]
        require(len(matches) == 1, "Элемент изменился. Ввод отменён")
        element = matches[0]
        control = Control.from_element(window.hwnd, element, selected.role)
        require(control.runtime == selected.runtime and control.rect == selected.rect, "Цель изменилась")
        verify_context()
        if action.action == "click":
            if submit:
                verify_submit()
            if selected.role == "option" and source.private:
                options = [entry for _, entry in current if entry.role == "option"]
                source.verify_choice(window, selected, options)
                if source.search_identity is not None:
                    searches = [(entry.runtime, entry.fingerprint) for _, entry in current
                                if entry.role == "textbox" and entry.label.casefold() in ("поиск", "search")]
                    require(searches == [source.search_identity], "Поиск изменился. Выберите получателя заново")
                verify_context()
            if selected.state == "dismiss_layer":
                require([entry for _, entry in controls(window, valid, source)] == [selected],
                        "Панель изменилась. Закрытие отменено")
                verify_context()
            native.click(checked_control(control, access), x, y)
            return metrics
        require(action.action == "fill" and selected.role == "textbox" and selected.state in ("empty", "search", "draft"),
                "Редактор недоступен")
        if vision:
            native.click(checked_control(control, access), x, y)
            wait_for(lambda: element.CurrentHasKeyboardFocus, "Поле не получило фокус", .8)
        else:
            element.SetFocus()
            wait_for(lambda: valid() and element.CurrentHasKeyboardFocus, "Поле не получило фокус", .8)
            if not editor:
                control.verify(x, y)
            else:
                require(tuple(automation.GetFocusedElement().GetRuntimeId()) == selected.runtime
                        and not element.CurrentIsPassword, "Поле ввода изменилось")
        verify_context()
        if selected.fingerprint:
            field = value_of(element)
            require(element.CurrentHasKeyboardFocus, "Поле потеряло фокус до замены")
            require(not element.CurrentIsPassword, "Поле стало защищённым")
            require(fingerprint(field.CurrentValue) == selected.fingerprint, "Текст изменился. Замена отменена")
            verify_context()
            mark("input_started")
            field.SetValue(action.text)
            mark("input")
        elif vision:
            verify_context()
            type_text(native, element, action.text)
        else:
            native.fill_empty(control, action.text)

        def confirmed():
            verify_context()
            current = element
            if type(source) is Accessible:
                matches = [e for e, entry in controls(window, valid, source)
                           if entry.runtime == selected.runtime and entry.role == selected.role
                           and entry.label == selected.label and entry.review == selected.review]
                require(len(matches) == 1, "Поле изменилось после ввода")
                current = matches[0]
            verified = value_of(current).CurrentValue.rstrip("\r\n") == action.text
            verify_context()
            return verified

        try:
            wait_for(confirmed, "Текст не подтверждён. Проверьте ввод, повтор отключён", 1.2)
        except (RuntimeError, COMError) as error:
            raise InputSent(str(error)) from None
        return metrics
