import ctypes as c
from ctypes import wintypes as w
from io import BytesIO
from time import perf_counter, sleep

from comtypes import COMError

from .quick import VISUAL, elapsed, outcome
from .win_ui import (
    Control,
    NativeInput,
    Input,
    InputSent,
    Mouse,
    absolute_axis,
    automation,
    bounds,
    desktop_bounds,
    foreground,
    guard,
    key_event,
    process,
    require,
    title,
    uia,
    user,
)

ROLES = {
    50000: "button",
    50002: "checkbox",
    50003: "combobox",
    50004: "textbox",
    50005: "link",
    50007: "option",
    50011: "menuitem",
    50013: "radio",
    50015: "slider",
    50019: "tab",
    50020: "text",
    50024: "treeitem",
    50025: "custom",
    50026: "group",
    50029: "row",
    50030: "document",
    50033: "pane",
    50031: "splitbutton",
}
KEYS = {"Tab": 9, "Enter": 13, "Space": 32, "ArrowLeft": 37, "ArrowUp": 38, "ArrowRight": 39, "ArrowDown": 40}
UI_FIELDS = (30001, 30003, 30005, 30010, 30011, 30019, 30022)


def windows():
    result = []

    @c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def collect(hwnd, _):
        if user.IsWindowVisible(hwnd) and not user.IsIconic(hwnd) and not user.GetWindow(hwnd, 4):
            name = title(hwnd)
            if name and name != "Program Manager" and "Tabrin" not in name:
                app = process(hwnd)
                if app:
                    result.append({"hwnd": hwnd, "title": name[:100], "app": app})
        return True

    user.EnumWindows(collect, 0)
    return result


def pid(hwnd):
    value = w.DWORD()
    user.GetWindowThreadProcessId(hwnd, c.byref(value))
    return value.value


class DesktopTarget:
    def execute(self, steps, valid, vision=None):
        start = perf_counter()
        rows = []
        try:
            with NativeInput() as native:
                for step in steps:
                    require(valid(), "Доступ отозван")
                    tick = perf_counter()
                    if step.action in VISUAL:
                        window = self.visual_window()
                        extra = vision.run(window, native, step, valid)
                    else:
                        extra = self.act(native, step)
                    rows.append({"action": step.action, "ms": elapsed(tick), **extra})
        except (RuntimeError, COMError, OSError) as exc:
            reason = str(exc) if isinstance(exc, RuntimeError) else "Окно не ответило. Проверьте результат"
            result = outcome(rows, start, reason, failed_action=steps[len(rows)].action if steps and len(rows) < len(steps) else None)
            if getattr(exc, "input_sent", False):
                result["input_sent"] = True
            return result
        return outcome(rows, start)


class Window(DesktopTarget):
    def __init__(self, hwnd, monitor=None):
        self.monitor = monitor
        item = (
            monitor.window_info(hwnd)
            if monitor
            else next((win for win in windows() if win["hwnd"] == hwnd), None)
        )
        require(item, "Окно больше недоступно")
        self.info = item
        self.hwnd = hwnd
        self.pid = pid(hwnd)
        self.root = automation.ElementFromHandle(hwnd)
        self.identity = tuple(self.root.GetRuntimeId())
        self.cache = automation.CreateCacheRequest()
        for prop in UI_FIELDS:
            self.cache.AddProperty(prop)

    def verify(self, active=True):
        guard()
        require(
            user.IsWindowVisible(self.hwnd)
            and not user.IsIconic(self.hwnd)
            and pid(self.hwnd) == self.pid
            and tuple(self.root.GetRuntimeId()) == self.identity,
            "Окно сменилось или закрыто",
        )
        if self.monitor:
            self.monitor.check_window(self.hwnd)
        if active:
            require(foreground() == self.hwnd, "Верните выбранное окно на передний план")

    def elements(self, selector, limit):
        self.verify()
        condition = automation.CreateTrueCondition()
        for key, prop in (("test_id", 30011), ("name", 30005)):
            if key in selector:
                condition = automation.CreatePropertyCondition(prop, selector[key])
                break
        matches = self.root.FindAllBuildCache(uia.TreeScope_Descendants, condition, self.cache)
        found = []
        for i in range(matches.Length):
            e = matches.GetElement(i)
            if e.CachedIsOffscreen or e.CachedIsPassword:
                continue
            r = e.CachedBoundingRectangle
            if r.right <= r.left or r.bottom <= r.top:
                continue
            if self.monitor and not self.monitor.covers((r.left, r.top, r.right, r.bottom)):
                continue
            name = e.CachedName or ""
            test_id = e.CachedAutomationId or ""
            role = ROLES.get(e.CachedControlType, "other")
            details = {"name": name, "test_id": test_id, "role": role}
            if not name and not test_id and not selector or any(details[k] != v for k, v in selector.items()):
                continue
            details.update(
                name=name[:180],
                enabled=bool(e.CachedIsEnabled),
                width=r.right - r.left,
                height=r.bottom - r.top,
            )
            found.append((e, details))
            if len(found) >= limit:
                break
        return found

    def lookup(self, step):
        start = perf_counter()
        while True:
            result = self.elements(step.selector(), 2)
            require(len(result) < 2, "Неоднозначная цель. Уточните role или test_id")
            if result and (result[0][1]["enabled"] or step.action == "wait"):
                element, details = result[0]
                control = Control.from_element(self.hwnd, element, details["role"])
                require(not step.name or control.name == step.name, "Название изменилось")
                require(
                    not step.test_id or element.CurrentAutomationId == step.test_id, "Идентификатор изменился"
                )
                if self.monitor:
                    require(self.monitor.covers(control.rect), "Элемент вне монитора")
                return control
            require(elapsed(start) < step.timeout_ms, "Цель не найдена или недоступна")
            sleep(0.045)

    def act(self, native, step):
        require(not step.hwnd or step.hwnd == self.hwnd, "Нет доступа к другому окну")
        require(
            step.action != "windows" and (step.action != "click" or step.selector()),
            "Нужно разрешение на весь монитор",
        )
        if step.action == "focus":
            self.verify(active=False)
            user.SetForegroundWindow(self.hwnd)
            start = perf_counter()
            while foreground() != self.hwnd and elapsed(start) < step.timeout_ms:
                guard()
                sleep(0.025)
            self.verify()
            return {}
        self.verify()
        if step.action == "observe":
            rows = self.elements(step.selector(), 101)
            return {"elements": [d for _, d in rows[:100]], "more": len(rows) > 100}
        if step.action == "press":
            require(step.key in KEYS, "Для остановки используйте Esc на компьютере")
            focus = automation.GetFocusedElement()
            require(
                focus and focus.CurrentProcessId == self.pid and not focus.CurrentIsPassword,
                "Проверьте фокус",
            )
            self.verify()
            if self.monitor:
                require(self.monitor.covers(bounds(focus)), "Фокус вне монитора")
            code = KEYS[step.key]
            native._send([key_event(code), key_event(code, up=True)])
            return {}
        if step.action == "scroll":
            left, top, right, bottom = bounds(self.root)
            x, y = (left + right) // 2, (top + bottom) // 2
            require(user.GetAncestor(user.WindowFromPoint(w.POINT(x, y)), 2) == self.hwnd, "Окно перекрыто")
            if self.monitor:
                require(self.monitor.covers((x, y, x + 1, y + 1)), "Точка вне монитора")
            ox, oy, width, height = desktop_bounds()
            wheel = (
                -120 * (1 if step.pixels > 0 else -1) * max(1, round(abs(step.pixels) / 100))
                if step.pixels
                else 0
            )
            self.verify()
            native._send(
                [
                    Input(mouse=Mouse(absolute_axis(x, ox, width), absolute_axis(y, oy, height), 0, 0xC001)),
                    Input(mouse=Mouse(data=wheel, flags=0x800)),
                ]
            )
            return {}
        control = self.lookup(step)
        self.verify()
        left, top, right, bottom = control.rect
        x, y = (left + right) // 2, (top + bottom) // 2
        if step.action == "read":
            control.verify(x, y)
            pattern = control.element.GetCurrentPattern(uia.UIA_TextPatternId)
            if pattern:
                text = pattern.QueryInterface(uia.IUIAutomationTextPattern).DocumentRange.GetText(4001)
            else:
                value = control.element.GetCurrentPattern(uia.UIA_ValuePatternId)
                text = (
                    value.QueryInterface(uia.IUIAutomationValuePattern).CurrentValue
                    if value
                    else control.name
                )
            self.verify()
            return {"text": text[:4000], "more": len(text) > 4000}
        if step.action == "click":
            if step.point is not None:
                x, y = left + step.point[0], top + step.point[1]
            native.click(control, x, y)
        elif step.action == "fill":
            require(control.role in ("textbox", "document"), "Ожидалось поле ввода")
            control.verify(x, y)
            control.element.SetFocus()
            self.verify()
            native.fill_empty(control, step.value)
            pattern = control.element.GetCurrentPattern(uia.UIA_ValuePatternId)
            field = pattern.QueryInterface(uia.IUIAutomationValuePattern)
            current = field.CurrentValue.rstrip("\r\n")
            if current != step.value.rstrip("\r\n"):
                detail = "В тексте есть встроенный объект или эмодзи" if "\ufffc" in current else "Текст не совпал"
                raise InputSent(f"{detail}. Проверьте поле перед продолжением. Повторный ввод отключён")
        elif step.action == "draw_path":
            require(control.role in ("group", "pane", "custom", "document"), "Укажите область рисования")
            points = [(left + dx, top + dy) for dx, dy in step.path]
            native.stroke(control, points, fast=True)
        else:
            require(step.action == "wait", "Недоступная команда")
        return {}

    def visual_window(self):
        self.verify()
        return self

    def client_box(self):
        rect = w.RECT()
        origin = w.POINT()
        require(
            user.GetClientRect(self.hwnd, c.byref(rect)) and user.ClientToScreen(self.hwnd, c.byref(origin)),
            "Недоступны границы окна",
        )
        require(0 < rect.right * rect.bottom <= 16000000, "Недопустимый размер окна")
        return origin.x, origin.y, origin.x + rect.right, origin.y + rect.bottom

    def capture(self):
        import mss
        from PIL import Image

        self.verify()
        fields = self.root.FindAll(4, automation.CreatePropertyCondition(30019, True))
        require(not fields.Length, "В окне присутствует защищённое поле")
        box = self.client_box()
        left, top = box[:2]

        def check():
            self.verify()
            require(self.client_box() == box, "Изменились границы окна")
            for x in range(left + 2, box[2], 48):
                for y in range(top + 2, box[3], 48):
                    require(
                        user.GetAncestor(user.WindowFromPoint(w.POINT(x, y)), 2) == self.hwnd,
                        "Окно перекрыто",
                    )

        check()
        with mss.MSS() as s:
            raw = s.grab(box)
        check()
        return box, Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

    def screenshot(self):
        _, image = self.capture()
        output = BytesIO()
        image.save(output, "PNG")
        return output.getvalue()
