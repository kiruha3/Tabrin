from dataclasses import dataclass
from hashlib import sha256
import re

from comtypes import COMError

from .quick import Step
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

    def summary(self, number):
        return [number, self.role, self.public, self.state]


def middle(rect):
    left, top, right, bottom = rect
    return (left + right) // 2, (top + bottom) // 2


def value_of(element):
    pattern = element.GetCurrentPattern(uia.UIA_ValuePatternId)
    require(pattern, "Поле не поддерживает адресный ввод")
    return pattern.QueryInterface(uia.IUIAutomationValuePattern)


def fingerprint(value):
    return sha256(value.encode("utf-8")).digest()


def item(element, role, label, public=None, review=False, replaceable=None):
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
            if replaceable and current:
                digest = fingerprint(current)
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


def standard(window):
    roles = {"button", "textbox", "checkbox", "combobox", "link", "option", "tab", "menuitem", "radio", "treeitem"}
    elements = window.elements({}, 200)
    documents = [bounds(e) for e, d in elements if d["role"] == "document"]
    for element, info in elements:
        name, role = info["name"].strip(), info["role"]
        if not info["enabled"] or role not in roles or not 0 < len(name) <= 80 or "\n" in name:
            continue
        x, y = middle(bounds(element))
        if documents and not any(l <= x < r and t <= y < b for l, t, r, b in documents):
            continue
        yield element, item(element, role, name)


class Accessible:
    use_current = False
    terms = ()
    private = False

    def current_name(self, window):
        return ""

    def verify_choice(self, window, item, options):
        pass

    def context_key(self, caption):
        return caption

    def review_target(self, window, caption):
        return caption

    def items(self, window):
        return standard(window)

    def after(self, window, action, selected, valid):
        return action.action == "fill"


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
                "чаты|звонки|контакты|календарь|встречи|файлы|контакты|назад|chats|calls|contacts|calendar|files|back", name, re.I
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
    from .vision import verify_scene

    mouse = cursor()
    check_cursor(mouse)
    box, image = window.capture()
    mark("frame")
    target = action.target or f'the {selected.role} "{selected.label}"'
    if selected.public != selected.label:
        target = f'the search result "{selected.label}"'
    left, top, right, bottom = selected.rect
    offset_x = offset_y = 0
    frame = image
    if direct and not selected.review and selected.role in ("textbox", "option"):
        offset_x = max(0, left - box[0] - 90)
        offset_y = max(0, top - box[1] - 80)
        frame = image.crop((offset_x, offset_y, min(image.width, right - box[0] + 90),
                            min(image.height, bottom - box[1] + 190)))
    px, py = vision.predict(frame, Step(action="locate", target=target[:200], timeout_ms=8000), valid)
    point = px + offset_x, py + offset_y
    x, y = box[0] + point[0], box[1] + point[1]
    metrics = dict(source="dexter", prediction_ms=vision.dexter.timing["prediction_ms"])
    if not (left <= x < right and top <= y < bottom):
        require(not direct, "Dexter не попал в выбранный элемент. Ввод отменён")
        metrics["source"] = "uia_fallback"
        x, y = middle(selected.rect)
        point = x-box[0], y-box[1]
    verify_scene(window, box, image, point, mouse)
    return (x, y), metrics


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
    def verify_context():
        window.verify()
        require(valid(), "Управление остановлено")
        require(expected_context is None or source.context_key(title(window.hwnd)) == expected_context,
                "Заголовок окна изменился. Действие отменено")

    if action.action == "scroll":
        result = window.execute([Step(action="scroll", pixels=action.pixels)], valid)
        require(result["ok"], result.get("error", "Прокрутка недоступна"))
        return
    if vision:
        (x, y), metrics = aim(window, valid, vision, action, selected, direct)
    else:
        (x, y), metrics = middle(selected.rect), dict(source="uia")
    matches = [e for e, entry in controls(window, valid, source) if entry == selected]
    require(len(matches) == 1, "Элемент изменился. Ввод отменён")
    element = matches[0]
    control = Control.from_element(window.hwnd, element, selected.role)
    require(control.runtime == selected.runtime and control.rect == selected.rect, "Цель изменилась")
    with NativeInput() as native:
        verify_context()
        if action.action == "click":
            native.click(control, x, y)
            return metrics
        require(action.action == "fill" and selected.role == "textbox" and selected.state in ("empty", "search", "draft"),
                "Редактор недоступен")
        if vision:
            native.click(control, x, y)
            wait_for(lambda: element.CurrentHasKeyboardFocus, "Поле не получило фокус", .8)
        else:
            element.SetFocus()
            wait_for(lambda: valid() and element.CurrentHasKeyboardFocus, "Поле не получило фокус", .8)
            control.verify(x, y)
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
            type_text(native, element, action.text)
        else:
            native.fill_empty(control, action.text)

        def confirmed():
            window.verify()
            require(valid(), "Управление остановлено")
            return value_of(element).CurrentValue.rstrip("\r\n") == action.text

        try:
            wait_for(confirmed, "Текст не подтверждён. Проверьте ввод, повтор отключён", 1.2)
        except RuntimeError as error:
            raise InputSent(str(error)) from None
        return metrics
