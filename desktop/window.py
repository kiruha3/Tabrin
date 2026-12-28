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
    dwm,
    foreground,
    frame_rect,
    guard,
    has_custom_shape,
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
UIA_E_ELEMENTNOTAVAILABLE = c.c_int32(0x80040201).value
GW_HWNDPREV = 3
DWMWA_CLOAKED = 14
WS_EX_TOOLWINDOW = 0x80
WS_EX_NOACTIVATE = 0x08000000
WS_EX_NOREDIRECTIONBITMAP = 0x00200000


def overlaps(first, second):
    a, b, c, d = first
    x, y, right, bottom = second
    return a < right and b < bottom and x < c and y < d


def check_uncovered(hwnd, box, *, allow_client_render=False):
    render_client_only = False
    seen = {hwnd}
    current = hwnd
    while True:
        c.set_last_error(0)
        current = user.GetWindow(current, GW_HWNDPREV)
        if not current:
            require(not c.get_last_error(), "Не удалось проверить порядок окон")
            break
        require(current not in seen, "Порядок окон изменился")
        seen.add(current)
        if not user.IsWindowVisible(current) or user.IsIconic(current):
            continue
        rect = frame_rect(current)
        if overlaps(rect, box):
            cloaked = w.DWORD()
            status = dwm.DwmGetWindowAttribute(current, DWMWA_CLOAKED, c.byref(cloaked), c.sizeof(cloaked))
            require(status == 0, "Не удалось проверить видимость окна")
            if cloaked.value:
                continue
            flags = WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
            covers = rect[0] <= box[0] and rect[1] <= box[1] and rect[2] >= box[2] and rect[3] >= box[3]
            style = user.GetWindowLongW(current, -20)
            require(allow_client_render and style & flags == flags, "Окно перекрыто")
            if not covers:
                require(style & WS_EX_NOREDIRECTIONBITMAP, "Окно перекрыто")
                x = (max(rect[0], box[0]) + min(rect[2], box[2])) // 2
                y = (max(rect[1], box[1]) + min(rect[3], box[3])) // 2
                require(user.GetAncestor(user.WindowFromPoint(w.POINT(x, y)), 2) == hwnd, "Окно перекрыто")
            render_client_only = True
    left, top, right, bottom = box
    if has_custom_shape(hwnd):
        points = ((x, y) for x in range(left + 2, right, 48) for y in range(top + 2, bottom, 48))
    else:
        points = (
            (left + 2, top + 2), (right - 3, top + 2),
            (left + 2, bottom - 3), (right - 3, bottom - 3),
            ((left + right) // 2, (top + bottom) // 2),
        )
    for x, y in points:
        require(user.GetAncestor(user.WindowFromPoint(w.POINT(x, y)), 2) == hwnd, "Окно перекрыто")
    return render_client_only


def capture_rect(box, area):
    if area is None:
        return box
    left, top, right, bottom = box
    x, y, width, height = area
    require(
        0 <= x < x + width <= right - left and 0 <= y < y + height <= bottom - top,
        "Область вне клиентской части окна",
    )
    return left + x, top + y, left + x + width, top + y + height


def redact(image, box, regions):
    left, top, right, bottom = box
    for x, y, r, b in regions:
        if not overlaps(box, (x - 4, y - 4, r + 4, b + 4)):
            continue
        image.paste((39, 49, 56), (
            max(0, x - left - 4), max(0, y - top - 4),
            min(right, r + 4) - left, min(bottom, b + 4) - top,
        ))
    return image


def windows(*, include_minimized=False):
    result = []

    @c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def collect(hwnd, _):
        if user.IsWindowVisible(hwnd) and (include_minimized or not user.IsIconic(hwnd)) and not user.GetWindow(hwnd, 4):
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


def client_bounds(hwnd):
    rect = w.RECT()
    origin = w.POINT()
    require(
        user.GetClientRect(hwnd, c.byref(rect)) and user.ClientToScreen(hwnd, c.byref(origin)),
        "Недоступны границы окна",
    )
    require(0 < rect.right * rect.bottom <= 16000000, "Недопустимый размер окна")
    return origin.x, origin.y, origin.x + rect.right, origin.y + rect.bottom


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
    def __init__(self, hwnd, monitor=None, *, mask_screenshots=False, mask_vision=False, allow_password=False):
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
        self.mask_screenshots = mask_screenshots
        self.mask_vision = mask_vision
        self.password_id = None
        self.filled_field = None
        if allow_password:
            require(not monitor, "Для ввода пароля выберите одно окно")
            self.password_id = tuple(self.password_field().GetRuntimeId())
            require(self.password_id, "Нет идентификатора поля")
        if not monitor:
            self.info.update(mask_screenshots=mask_screenshots, mask_vision=mask_vision, allow_password=allow_password)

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
            self.monitor.lookup()
            self.monitor.check_window(self.hwnd)
        if active:
            require(foreground() == self.hwnd, "Верните выбранное окно на передний план")
        if self.filled_field is not None:
            try:
                require(self.filled_field.CurrentIsPassword, "Снова скройте введённый пароль")
            except COMError as error:
                if error.hresult != UIA_E_ELEMENTNOTAVAILABLE:
                    raise
                self.filled_field = None

    def protected_fields(self):
        condition = automation.CreatePropertyCondition(uia.UIA_IsPasswordPropertyId, True)
        items = self.root.FindAll(uia.TreeScope_Descendants, condition)
        return [items.GetElement(i) for i in range(items.Length)]

    def protected_regions(self, box):
        regions = []
        for field in self.protected_fields():
            rect = bounds(field)
            x, y, right, bottom = rect
            require(right > x and bottom > y, "Не удалось определить границы защищённого поля")
            if overlaps(rect, box):
                regions.append(rect)
            else:
                require(field.CurrentIsOffscreen, "Защищённое поле вне границ окна")
        return sorted(regions)

    def password_field(self):
        fields = [e for e in self.protected_fields() if not e.CurrentIsOffscreen]
        require(len(fields) == 1, "Нужно одно видимое поле пароля")
        field = fields[0]
        left, top, right, bottom = self.client_box()
        x, y, r, b = bounds(field)
        require(
            field.CurrentIsEnabled and field.CurrentIsPassword and field.CurrentProcessId == self.pid
            and left <= x < r <= right and top <= y < b <= bottom,
            "Недоступное поле пароля",
        )
        return field

    def fill_password(self, value, valid):
        with NativeInput():
            self.verify()
            require(self.password_id and not self.monitor and valid(), "Нет разрешения на ввод пароля")
            field = self.password_field()
            require(tuple(field.GetRuntimeId()) == self.password_id, "Поле пароля изменилось")
            pattern = field.GetCurrentPattern(uia.UIA_ValuePatternId)
            require(pattern, "Адресный ввод недоступен")
            writer = pattern.QueryInterface(uia.IUIAutomationValuePattern)
            require(not writer.CurrentIsReadOnly, "Поле только для чтения")
            field.SetFocus()
            self.verify()
            current = self.password_field()
            require(
                tuple(current.GetRuntimeId()) == self.password_id and field.CurrentHasKeyboardFocus
                and field.CurrentIsPassword, "Ввод пароля отменён",
            )
            self.verify()
            require(valid(), "Доступ отозван")
            self.password_id = None
            self.info["allow_password"] = False
            self.filled_field = field
            writer.SetValue(value)

    def elements(self, selector, limit):
        for delay in (0, .03, .08):
            if delay:
                sleep(delay)
            self.verify()
            try:
                return self._read_elements(selector, limit)
            except COMError as error:
                if error.hresult != UIA_E_ELEMENTNOTAVAILABLE:
                    raise
        raise RuntimeError("Элементы окна недоступны после обновления интерфейса")

    def _read_elements(self, selector, limit):
        condition = automation.CreateTrueCondition()
        for key, prop in (("test_id", 30011), ("name", 30005)):
            if key in selector:
                condition = automation.CreatePropertyCondition(prop, selector[key])
                break
        if selector == {"role": "document"}:
            condition = automation.CreatePropertyCondition(30003, 50030)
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
            unnamed = not name and not test_id and not selector and role not in ("radio", "checkbox")
            if unnamed or any(details[k] != v for k, v in selector.items()):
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
            require(
                not any(overlaps(control.rect, rect) for rect in self.protected_regions(self.client_box())),
                "Элемент содержит защищённое поле",
            )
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
            require(not control.element.CurrentIsPassword, "Поле с защищённым вводом")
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
        return client_bounds(self.hwnd)

    def capture(self, *, screenshot=False, area=None):
        import mss
        from PIL import Image

        self.verify()
        box = self.client_box()
        rect = capture_rect(box, area)

        def check():
            self.verify()
            require(self.client_box() == box, "Изменились границы окна")
            allow = getattr(self, "allow_client_render", False) and not screenshot and area is None and not self.monitor
            return check_uncovered(self.hwnd, rect, allow_client_render=allow) is True

        regions = self.protected_regions(box)
        mask = self.mask_screenshots if screenshot else self.mask_vision
        require(not regions or mask, "Для этой функции снимки с защищённым полем запрещены")
        if check():
            from .window_render import render_client

            image = render_client(self.hwnd, rect[2] - rect[0], rect[3] - rect[1])
            check()
        else:
            with mss.MSS() as s:
                raw = s.grab(rect)
            require(not check(), "Во время захвата появился слой поверх окна")
            image = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        require(regions == self.protected_regions(box), "Защищённое поле изменилось во время снимка")
        return box, redact(image, rect, regions)

    def screenshot(self):
        _, image = self.capture(screenshot=True)
        output = BytesIO()
        image.save(output, "PNG")
        return output.getvalue()
